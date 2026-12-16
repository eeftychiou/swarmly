"""Cost estimate per turn (§7.3, slice 6.5 / #700).

The estimate is computed at turn record time from the turn's own billing context: the price
row for its adapter + model in force at the turn's start (latest ``valid_from`` not after it),
the UTC window in force at that start (peak/off-peak), and the token kinds the turn reported.
Unknown -> ``None``, never ``$0``; a needed kind with no rate makes the whole estimate
``None``, not a partial sum; a folded/unreportable kind is priced at its folded total and
marked approximately; a plan-account turn is API-equivalent, never Spend.
"""

from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.state import keys as K
from swarmly.telegram import prices as prices_mod
from swarmly.telegram import usage as us
from swarmly.telegram.adapters.base import AdapterReply
from tests.test_prices import FakeStore
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config


def at(year, month, day, hour=0, minute=0):
    return datetime.datetime(year, month, day, hour, minute,
                             tzinfo=datetime.timezone.utc).timestamp()


#: 2026-12-14 is a Monday: 02:00 UTC is inside the peak windows, 12:00 is off-peak (default).
PEAK = at(2026, 12, 14, 2, 0)
OFF_PEAK = at(2026, 12, 14, 12, 0)
SATURDAY_PEAK_HOURS = at(2026, 12, 19, 2, 0)


class CostChannelTests(unittest.TestCase):
    def channel(self, *, alias="DeepSeek", adapter_type="dsh",
                model="deepseek-flash", store=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = make_config(
            agent={"name": f"{alias}Bot", "alias": alias},
            adapter={"type": adapter_type, "model": model},
        )
        config.source_path = Path(tmp.name) / "config.yaml"
        config.bus.repo = str(tmp.name)
        channel = make_channel(config)
        if store is not None:
            channel.state_link.store = store
        return channel

    def row(self, channel, meta, *, started=PEAK):
        reply = AdapterReply(text="ok", meta=dict(meta))
        ev = event(f"@{channel.config.identity.name} hi", author_id=ADMIN_ID,
                   username="admin", is_bot=False, thread_id=None)
        return channel.record_turn(started=started, ended=started + 1, event=ev,
                                   reply=reply)

    # -- arithmetic and windows -----------------------------------------------------

    def test_a_peak_turn_sums_each_token_kind_at_its_rate(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_cache_read": 1_000_000, "tokens_out": 1_000_000})
        # 1M*0.30 + 1M*0.006 + 1M*1.20 = 1.506 USD, peak multiplier 1.0
        self.assertAlmostEqual(row.cost_est_usd, 1.506, places=9)
        self.assertEqual(row.price_id, "dsh/deepseek-flash@2026-12-14")
        self.assertEqual((row.adapter, row.account, row.cost_kind),
                         ("dsh", "deepseek-api", "spend"))
        self.assertIs(getattr(row, "cost_est_approx", None), False)

    def test_an_off_peak_turn_applies_the_default_multiplier(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_cache_read": 1_000_000, "tokens_out": 1_000_000}, started=OFF_PEAK)
        self.assertAlmostEqual(row.cost_est_usd, 0.753, places=9)
        self.assertEqual(row.price_id, "dsh/deepseek-flash@2026-12-14")

    def test_weekend_peak_hours_are_off_peak(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_cache_read": 1_000_000, "tokens_out": 1_000_000},
            started=SATURDAY_PEAK_HOURS)
        self.assertAlmostEqual(row.cost_est_usd, 0.753, places=9)

    def test_a_glob_price_row_is_matched_and_named(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-v4-flash-0614", "tokens_fresh_in": 1_000_000,
            "tokens_out": 0}, started=OFF_PEAK)
        # 1M*0.30 * 0.5 = 0.15 USD
        self.assertAlmostEqual(row.cost_est_usd, 0.15, places=9)
        self.assertEqual(row.price_id, "dsh/deepseek-v4-flash@2026-12-14")

    # -- unknown stays None ---------------------------------------------------------

    def test_a_turn_before_the_price_row_has_no_estimate_not_zero(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_out": 1_000_000}, started=at(2026, 12, 13, 2, 0))
        self.assertIsNone(row.cost_est_usd)
        self.assertEqual(row.price_id, "")

    def test_an_unknown_model_has_no_estimate(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "no-such-model", "tokens_fresh_in": 1_000_000,
            "tokens_out": 1_000_000})
        self.assertIsNone(row.cost_est_usd)
        self.assertEqual(row.price_id, "")

    def test_unknown_tokens_make_the_estimate_none_not_zero(self):
        channel = self.channel()
        row = self.row(channel, {"model": "deepseek-flash"})
        self.assertIsNone(row.cost_est_usd)
        self.assertEqual(row.price_id, "dsh/deepseek-flash@2026-12-14")

    def test_an_unknown_output_side_makes_the_estimate_none_not_partial(self):
        channel = self.channel()
        row = self.row(channel, {"model": "deepseek-flash",
                                 "tokens_fresh_in": 1_000_000})
        self.assertIsNone(row.cost_est_usd)

    # -- missing rates and folded totals -------------------------------------------

    def test_a_reported_kind_with_no_rate_makes_the_whole_estimate_none(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_cache_write": 1_000_000, "tokens_out": 1_000_000})
        self.assertIsNone(row.cost_est_usd)
        self.assertEqual(row.price_id, "dsh/deepseek-flash@2026-12-14")

    def test_a_reported_zero_needs_no_rate(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_cache_write": 0, "tokens_out": 1_000_000})
        self.assertAlmostEqual(row.cost_est_usd, 1.5, places=9)
        self.assertIs(getattr(row, "cost_est_approx", None), False)

    def test_folded_totals_are_priced_at_the_in_and_out_rates_and_marked_approx(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_in": 1_000_000,
            "tokens_out": 1_000_000}, started=OFF_PEAK)
        # (1M*0.30 + 1M*1.20) * 0.5 = 0.75 USD
        self.assertAlmostEqual(row.cost_est_usd, 0.75, places=9)
        self.assertIs(getattr(row, "cost_est_approx", None), True)

    def test_folded_residual_input_is_priced_at_in_and_marked_approx(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_in": 1_000_000,
            "tokens_fresh_in": 400_000, "tokens_out": 1_000_000})
        # 400k*0.30 fresh + 600k*0.30 folded + 1M*1.20 out = 1.50 USD
        self.assertAlmostEqual(row.cost_est_usd, 1.5, places=9)
        self.assertIs(getattr(row, "cost_est_approx", None), True)

    def test_a_retired_cache_kind_outside_the_capability_is_approx(self):
        store = FakeStore({
            K.price("google/gemini-pro", "2026-12-01"): {
                "id": "google/gemini-pro", "adapter": "antigravity",
                "model": "gemini-pro", "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 1.0, "cache_read": 0.1, "out": 2.0},
            },
        })
        channel = self.channel(alias="Hydrogen", adapter_type="antigravity",
                               model="gemini-pro", store=store)
        row = self.row(channel, {
            "model": "gemini-pro", "tokens_fresh_in": 500_000,
            "tokens_cache_read": 1_000_000, "tokens_out": 500_000,
            "total_cost_usd": 0.9, "cost_kind": "spend"})
        # 500k*1.0 + 1M*0.1 + 500k*2.0 = 1.6 USD; Antigravity cannot report cache_write
        self.assertAlmostEqual(row.cost_est_usd, 1.6, places=9)
        self.assertIs(getattr(row, "cost_est_approx", None), True)
        self.assertEqual(row.price_id, "google/gemini-pro@2026-12-01")

    # -- cost kind: a plan turn never lands in Spend --------------------------------

    def test_a_plan_account_turn_is_api_equivalent_even_if_the_runtime_says_spend(self):
        store = FakeStore({
            K.price("google/gemini-pro", "2026-12-01"): {
                "id": "google/gemini-pro", "adapter": "antigravity",
                "model": "gemini-pro", "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 1.0, "out": 2.0},
            },
        })
        channel = self.channel(alias="Hydrogen", adapter_type="antigravity",
                               model="gemini-pro", store=store)
        row = self.row(channel, {
            "model": "gemini-pro", "tokens_fresh_in": 1_000_000, "tokens_out": 0,
            "total_cost_usd": 0.9, "cost_kind": "spend"})
        self.assertEqual(row.cost_kind, "api_equivalent")
        self.assertEqual(row.account, "google-ultra")
        self.assertAlmostEqual(row.cost_usd, 0.9, places=9)   # reported value kept
        self.assertNotEqual(row.cost_kind, "spend")

    def test_a_claude_turn_on_the_claude_max_plan_is_api_equivalent(self):
        store = FakeStore({
            K.price("claude/claude-sonnet-4-5", "2026-12-01"): {
                "id": "claude/claude-sonnet-4-5", "adapter": "claude",
                "model": "claude-sonnet-4-5", "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 3.0, "out": 15.0},
            },
        })
        channel = self.channel(alias="Claudebot", adapter_type="claude",
                               model="claude-sonnet-4-5", store=store)
        # Feed the meta ClaudeThreadAdapter._turn_cost really leaves on a reply: this turn's
        # share in cost_usd, the session total in session_cost_usd, and no reported cost_kind.
        from swarmly.telegram.adapters.claude import ClaudeThreadAdapter
        reply = AdapterReply(text="ok", meta={
            "model": "claude-sonnet-4-5", "tokens_fresh_in": 1_000_000,
            "tokens_out": 100_000, "total_cost_usd": 0.9})
        ClaudeThreadAdapter("Claudebot")._turn_cost("s-1", reply, created=True)
        self.assertEqual(reply.meta["cost_usd"], 0.9)
        self.assertEqual(reply.meta["session_cost_usd"], 0.9)
        self.assertNotIn("cost_kind", reply.meta)
        row = self.row(channel, reply.meta)
        self.assertEqual(row.cost_kind, "api_equivalent")
        self.assertEqual(row.account, "claude-max")
        self.assertAlmostEqual(row.cost_usd, 0.9, places=9)
        self.assertAlmostEqual(row.cost_est_usd, 4.5, places=9)

    def test_an_estimate_failure_still_records_the_row_with_the_reported_kind(self):
        store = FakeStore({
            K.price("google/gemini-pro", "2026-12-01"): {
                "id": "google/gemini-pro", "adapter": "antigravity",
                "model": "gemini-pro", "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 1.0, "out": 2.0},
            },
        })
        channel = self.channel(alias="Hydrogen", adapter_type="antigravity",
                               model="gemini-pro", store=store)
        ev = event("@HydrogenBot hi", author_id=ADMIN_ID, username="admin",
                   is_bot=False, thread_id=None)
        reply = AdapterReply(text="ok", meta={
            "model": "gemini-pro", "tokens_fresh_in": 1_000_000, "tokens_out": 0,
            "total_cost_usd": 0.9, "cost_kind": "spend"})
        context = {"project": "", "role": "", "adapter": "antigravity",
                   "account": "google-ultra"}
        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            with mock.patch("swarmly.telegram.usage.estimate_cost",
                            side_effect=RuntimeError("boom")):
                row = channel.record_turn(started=PEAK, ended=PEAK + 1, event=ev,
                                          reply=reply, context=context)
        self.assertIsNotNone(row)
        self.assertEqual(channel.usage_ledger().entries, [row])
        self.assertEqual((row.tokens_fresh_in, row.tokens_in), (1_000_000, 1_000_000))
        self.assertIsNone(row.cost_est_usd)
        self.assertEqual(row.price_id, "")
        self.assertEqual(row.cost_kind, "spend")
        self.assertTrue(any("could not estimate" in r.getMessage()
                            for r in captured.records), captured.output)

    def test_a_kind_derivation_failure_still_records_the_row(self):
        store = FakeStore({
            K.price("google/gemini-pro", "2026-12-01"): {
                "id": "google/gemini-pro", "adapter": "antigravity",
                "model": "gemini-pro", "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 1.0, "out": 2.0},
            },
        })
        channel = self.channel(alias="Hydrogen", adapter_type="antigravity",
                               model="gemini-pro", store=store)
        ev = event("@HydrogenBot hi", author_id=ADMIN_ID, username="admin",
                   is_bot=False, thread_id=None)
        reply = AdapterReply(text="ok", meta={
            "model": "gemini-pro", "tokens_fresh_in": 1_000_000, "tokens_out": 0,
            "cost_kind": "spend"})
        context = {"project": "", "role": "", "adapter": "antigravity",
                   "account": "google-ultra"}
        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            with mock.patch("swarmly.telegram.usage.cost_kind_for_billing",
                            side_effect=RuntimeError("boom")):
                row = channel.record_turn(started=PEAK, ended=PEAK + 1, event=ev,
                                          reply=reply, context=context)
        self.assertIsNotNone(row)
        self.assertEqual(row.cost_kind, "spend")
        self.assertIsNone(row.cost_est_usd)
        self.assertTrue(any("could not estimate" in r.getMessage()
                            for r in captured.records), captured.output)

    def test_a_metered_account_turn_is_spend_even_if_the_runtime_says_api_equivalent(self):
        channel = self.channel()
        row = self.row(channel, {
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_out": 0, "total_cost_usd": 0.3,
            "cost_kind": "api_equivalent"})
        self.assertEqual(row.cost_kind, "spend")
        self.assertEqual(row.account, "deepseek-api")

    def test_a_price_book_failure_still_records_the_row_without_an_estimate(self):
        channel = self.channel()
        ev = event("@DeepSeekBot hi", author_id=ADMIN_ID, username="admin",
                   is_bot=False, thread_id=None)
        reply = AdapterReply(text="ok", meta={
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_out": 0, "cost_kind": "spend"})
        context = {"project": "", "role": "", "adapter": "dsh",
                   "account": "deepseek-api"}
        with mock.patch("swarmly.telegram.prices.effective_book",
                        side_effect=RuntimeError("boom")):
            row = channel.record_turn(started=PEAK, ended=PEAK + 1, event=ev,
                                      reply=reply, context=context)
        self.assertIsNone(row.cost_est_usd)
        self.assertEqual(row.price_id, "")
        self.assertEqual(row.cost_kind, "spend")

    def test_a_turn_whose_account_was_removed_keeps_the_reported_kind(self):
        channel = self.channel()
        ev = event("@DeepSeekBot hi", author_id=ADMIN_ID, username="admin",
                   is_bot=False, thread_id=None)
        reply = AdapterReply(text="ok", meta={
            "model": "deepseek-flash", "tokens_fresh_in": 1_000_000,
            "tokens_out": 0, "cost_kind": "api_equivalent"})
        context = {"project": "", "role": "", "adapter": "dsh",
                   "account": "gone-account"}
        row = channel.record_turn(started=PEAK, ended=PEAK + 1, event=ev,
                                  reply=reply, context=context)
        self.assertEqual(row.cost_kind, "api_equivalent")
        self.assertAlmostEqual(row.cost_est_usd, 0.3, places=9)

    def test_a_bot_with_no_account_keeps_the_reported_kind_and_folded_approx(self):
        store = FakeStore({
            K.price("echo/local", "2026-12-01"): {
                "id": "echo/local", "adapter": "echo", "model": "local",
                "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 1.0, "out": 2.0},
            },
        })
        channel = self.channel(alias="Hermes", adapter_type="echo", model="local",
                               store=store)
        row = self.row(channel, {
            "model": "local", "tokens_in": 1_000_000, "tokens_out": 1_000_000,
            "cost_kind": "spend"})
        self.assertEqual(row.account, "")
        self.assertEqual(row.cost_kind, "spend")
        self.assertAlmostEqual(row.cost_est_usd, 3.0, places=9)
        self.assertIs(getattr(row, "cost_est_approx", None), True)


def book_with(*, adapter="dsh", model="m", rates=None, valid_from="2026-12-01"):
    row = prices_mod.PriceRow.from_dict({
        "id": f"{adapter}/{model}", "adapter": adapter, "model": model,
        "valid_from": valid_from, "usd_per_mtok": dict(rates or {"in": 1.0, "out": 2.0}),
    })
    return prices_mod.PriceBook((), (row,))


class PureCostEstimateTests(unittest.TestCase):
    def test_the_approx_flag_round_trips_and_old_rows_default_to_false(self):
        row = us.Entry(alias="DeepSeek", started=PEAK, cost_est_usd=0.5,
                       price_id="dsh/x@2026-12-01", cost_est_approx=True)
        data = row.to_dict()
        self.assertIs(data["cost_est_approx"], True)
        self.assertIs(us.Entry.from_dict(data).cost_est_approx, True)
        old = {"alias": "DeepSeek", "started": PEAK, "cost_est_usd": 0.5}
        self.assertIs(us.Entry.from_dict(old).cost_est_approx, False)

    def test_cost_kind_comes_from_billing_and_keeps_reported_when_unknown(self):
        self.assertEqual(us.cost_kind_for_billing("plan", "spend"), "api_equivalent")
        self.assertEqual(us.cost_kind_for_billing("metered", "api_equivalent"), "spend")
        self.assertEqual(us.cost_kind_for_billing(None, "api_equivalent"),
                         "api_equivalent")
        self.assertIsNone(us.cost_kind_for_billing(None, None))
        self.assertEqual(us.cost_kind_for_billing("weird", "spend"), "spend")

    def test_a_kind_outside_the_capability_marks_approx_and_full_capability_does_not(self):
        book = book_with(adapter="antigravity",
                         rates={"in": 1.0, "cache_read": 0.2, "out": 2.0})
        entry = us.Entry(alias="A", started=PEAK, adapter="antigravity", model="m",
                         tokens_fresh_in=1_000_000, tokens_cache_read=1_000_000,
                         tokens_out=1_000_000)
        partial = ("tokens_fresh_in", "tokens_cache_read", "tokens_out",
                   "tokens_reasoning")
        without_cache_write = us.estimate_cost(entry, book, capabilities=partial)
        self.assertAlmostEqual(without_cache_write.cost_est_usd, 3.2, places=9)
        self.assertIs(without_cache_write.approx, True)
        full = ("tokens_fresh_in", "tokens_cache_read", "tokens_cache_write",
                "tokens_out", "tokens_reasoning")
        with_cache_write = us.estimate_cost(entry, book, capabilities=full)
        self.assertAlmostEqual(with_cache_write.cost_est_usd, 3.2, places=9)
        self.assertIs(with_cache_write.approx, False)

    def test_an_empty_capability_prices_folded_totals_and_marks_approx(self):
        book = book_with(adapter="echo", rates={"in": 1.0, "out": 2.0})
        entry = us.Entry(alias="A", started=PEAK, adapter="echo", model="m",
                         tokens_in=1_000_000, tokens_out=500_000)
        result = us.estimate_cost(entry, book)         # capability looked up by adapter
        self.assertAlmostEqual(result.cost_est_usd, 2.0, places=9)
        self.assertIs(result.approx, True)
        self.assertEqual(result.price_id, "echo/m@2026-12-01")

    def test_a_folded_residual_without_an_in_rate_is_unknown(self):
        book = book_with(rates={"out": 2.0})
        entry = us.Entry(alias="A", started=PEAK, adapter="dsh", model="m",
                         tokens_fresh_in=400_000, tokens_in=1_000_000,
                         tokens_out=1_000_000)
        result = us.estimate_cost(entry, book,
                                  capabilities=("tokens_fresh_in", "tokens_out"))
        self.assertIsNone(result.cost_est_usd)
        self.assertEqual(result.price_id, "dsh/m@2026-12-01")

    def test_a_positive_output_without_an_out_rate_is_unknown(self):
        book = book_with(rates={"in": 1.0})
        entry = us.Entry(alias="A", started=PEAK, adapter="dsh", model="m",
                         tokens_fresh_in=1_000_000, tokens_out=1_000_000)
        result = us.estimate_cost(entry, book,
                                  capabilities=("tokens_fresh_in", "tokens_out"))
        self.assertIsNone(result.cost_est_usd)
        self.assertEqual(result.price_id, "dsh/m@2026-12-01")

    def test_a_reported_zero_output_needs_no_out_rate(self):
        book = book_with(rates={"in": 1.0})
        entry = us.Entry(alias="A", started=PEAK, adapter="dsh", model="m",
                         tokens_fresh_in=1_000_000, tokens_out=0)
        result = us.estimate_cost(entry, book,
                                  capabilities=("tokens_fresh_in", "tokens_cache_read",
                                                "tokens_cache_write", "tokens_out"))
        self.assertAlmostEqual(result.cost_est_usd, 1.0, places=9)
        self.assertIs(result.approx, False)

    def test_a_folded_residual_after_reported_zeros_still_needs_an_in_rate(self):
        book = book_with(rates={"out": 2.0})
        entry = us.Entry(alias="A", started=PEAK, adapter="dsh", model="m",
                         tokens_fresh_in=0, tokens_in=1_000_000, tokens_out=0)
        result = us.estimate_cost(entry, book,
                                  capabilities=("tokens_fresh_in", "tokens_cache_read",
                                                "tokens_cache_write", "tokens_out"))
        self.assertIsNone(result.cost_est_usd)
        self.assertEqual(result.price_id, "dsh/m@2026-12-01")


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
