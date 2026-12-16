"""Check prices against LiteLLM/OpenRouter and accept row by row (§7.3, slice 6.8 / #703).

The tests read recorded fixtures only (no live fetch), normalize both public price-list shapes
to USD per million tokens, diff them against the effective price book, and prove nothing is
applied until an admin accepts a specific proposal; malformed upstream data is refused.
"""

from __future__ import annotations

import datetime
import importlib
import json
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import prices as prices_mod

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "prices"
LITELLM_FIXTURE = FIXTURES / "litellm-models-2026-12-16.json"
OPENROUTER_FIXTURE = FIXTURES / "openrouter-models-2026-12-16.json"
LITELLM_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
               "model_prices_and_context_window.json")
OPENROUTER_URL = "https://openrouter.ai/api/v1/models"


def price_check_module():
    try:
        return importlib.import_module("swarmly.telegram.desk.price_check")
    except ModuleNotFoundError as exc:      # parent commit: the slice does not exist yet
        raise AssertionError("swarmly.telegram.desk.price_check is missing") from exc


def fixture(path):
    return json.loads(path.read_text(encoding="utf-8"))


def single_book(*rows):
    return prices_mod.PriceBook((), tuple(rows))


def row(model="deepseek-flash", *, adapter="dsh", rates=None, valid_from="2026-12-14",
        windows=None, source="https://api-docs.deepseek.com/quick_start/pricing"):
    data = {
        "id": f"{adapter}/{model}", "adapter": adapter, "model": model,
        "valid_from": valid_from,
        "usd_per_mtok": dict(rates or {"in": 0.30, "cache_read": 0.006, "out": 1.20}),
        "source": source, "as_of": valid_from,
    }
    if windows:
        data["windows"] = windows
    return prices_mod.PriceRow.from_dict(data)


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.pc = price_check_module()

    def test_litellm_fixture_is_parsed_as_per_mtok_rates_with_no_live_fetch(self):
        recorded = fixture(LITELLM_FIXTURE)
        with mock.patch("socket.socket", side_effect=AssertionError("live fetch")):
            entries = self.pc.parse_litellm(recorded["payload"],
                                            as_of=recorded["fetched"],
                                            source=recorded["source"])
        by_model = {entry.model: entry for entry in entries}
        self.assertIn("deepseek-flash", by_model)
        flash = by_model["deepseek-flash"]
        self.assertEqual((flash.source_name, flash.source_url, flash.as_of,
                          flash.provider, flash.upstream_id),
                         ("litellm", LITELLM_URL, "2026-12-16", "deepseek",
                          "deepseek/deepseek-flash"))
        self.assertEqual(sorted(flash.usd_per_mtok), ["cache_read", "in", "out"])
        self.assertAlmostEqual(flash.usd_per_mtok["in"], 0.32, places=9)
        self.assertAlmostEqual(flash.usd_per_mtok["cache_read"], 0.007, places=9)
        self.assertAlmostEqual(flash.usd_per_mtok["out"], 1.30, places=9)
        # metadata without rates is skipped silently; a one-rate chat entry is reported
        self.assertNotIn("sample_spec", by_model)
        self.assertIn("gpt-5", by_model)
        self.assertEqual([item["upstream_id"] for item in entries.skipped],
                         ["twelvelabs.pegasus-1-2-v1:0"])
        self.assertIn("missing", entries.skipped[0]["reason"])

    def test_openrouter_fixture_parses_string_prices_as_per_mtok(self):
        recorded = fixture(OPENROUTER_FIXTURE)
        with mock.patch("socket.socket", side_effect=AssertionError("live fetch")):
            entries = self.pc.parse_openrouter(recorded["payload"],
                                               as_of=recorded["fetched"],
                                               source=recorded["source"])
        by_model = {entry.model: entry for entry in entries}
        flash = by_model["deepseek-flash"]
        self.assertEqual((flash.source_name, flash.source_url, flash.provider,
                          flash.as_of), ("openrouter", OPENROUTER_URL, "deepseek",
                                         "2026-12-16"))
        self.assertAlmostEqual(flash.usd_per_mtok["in"], 0.30, places=9)
        self.assertAlmostEqual(flash.usd_per_mtok["cache_read"], 0.006, places=9)
        self.assertAlmostEqual(flash.usd_per_mtok["out"], 1.20, places=9)
        pro = by_model["deepseek-v4-pro"]
        self.assertAlmostEqual(pro.usd_per_mtok["in"], 1.40, places=9)
        self.assertAlmostEqual(pro.usd_per_mtok["out"], 4.00, places=9)
        # live shapes: the -1 sentinel and a :batch variant are skipped and reported
        self.assertEqual({item["upstream_id"] for item in entries.skipped},
                         {"openrouter/auto",
                          "deepseek/deepseek-v4-flash-0731:batch"})
        reasons = {item["upstream_id"]: item["reason"] for item in entries.skipped}
        self.assertIn("-1", reasons["openrouter/auto"])
        self.assertIn("variant", reasons["deepseek/deepseek-v4-flash-0731:batch"])
        self.assertNotIn("auto", by_model)


    def test_litellm_prefix_fallback_and_non_chat_modes_are_handled(self):
        entries = self.pc.parse_litellm({
            "deepseek/custom-model": {
                "input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002},
            "deepseek/embed": {
                "input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002,
                "mode": "embedding"},
        }, as_of="2026-12-16")
        self.assertEqual([(e.provider, e.model) for e in entries],
                         [("deepseek", "custom-model")])
        self.assertEqual(len(entries.skipped), 1)
        self.assertIn("not a chat model", entries.skipped[0]["reason"])

    def test_as_of_accepts_date_and_datetime_and_text_json_is_parsed(self):
        payload = ('{"deepseek/deepseek-flash": {"input_cost_per_token": 0.00000032, '
                   '"output_cost_per_token": 0.0000013, "litellm_provider": "deepseek"}}')
        entries = self.pc.parse_litellm(
            payload, as_of=datetime.date(2026, 12, 16))
        self.assertEqual(entries[0].as_of, "2026-12-16")
        as_bytes = self.pc.parse_litellm(
            payload.encode("utf-8"), as_of="2026-12-16")
        self.assertEqual(as_bytes[0].model, "deepseek-flash")
        entries = self.pc.parse_openrouter(
            {"data": [{"id": "deepseek/deepseek-flash",
                       "pricing": {"prompt": "0.0000003",
                                   "completion": "0.0000012"}}]},
            as_of=datetime.datetime(2026, 12, 16, 12, 0))
        self.assertEqual(entries[0].as_of, "2026-12-16")

    def test_upstream_price_objects_refuse_bad_rates_and_fields(self):
        base = {"source_name": "litellm", "source_url": LITELLM_URL,
                "as_of": "2026-12-16", "provider": "deepseek", "model": "m",
                "upstream_id": "deepseek/m",
                "usd_per_mtok": {"in": 0.1, "out": 0.2}}
        for patch in (
            {"usd_per_mtok": {"in": 0.1}},
            {"usd_per_mtok": {"in": 0.1, "out": 0.2, "bogus": 1.0}},
            {"usd_per_mtok": {"in": -1.0, "out": 0.2}},
            {"source_url": "file:///tmp/x"},
            {"as_of": "16-12-2026"},
            {"model": ""},
            {"source_name": ""},
        ):
            data = {**base, **patch}
            with self.subTest(patch=patch), self.assertRaises(self.pc.PriceCheckError):
                self.pc.UpstreamPrice(**data)


class DiffTests(unittest.TestCase):
    def setUp(self):
        self.pc = price_check_module()
        self.book = prices_mod.load_defaults()
        self.litellm = fixture(LITELLM_FIXTURE)
        self.openrouter = fixture(OPENROUTER_FIXTURE)

    def proposals(self):
        with mock.patch("socket.socket", side_effect=AssertionError("live fetch")):
            return self.pc.check_prices(
                self.book, litellm=self.litellm["payload"],
                openrouter=self.openrouter["payload"], as_of="2026-12-16",
                litellm_source=self.litellm["source"],
                openrouter_source=self.openrouter["source"])

    def test_only_changed_rows_are_proposed_from_the_recorded_fixtures(self):
        proposals = self.proposals()
        self.assertEqual({item["upstream_id"] for item in proposals.skipped}, {
            "twelvelabs.pegasus-1-2-v1:0", "openrouter/auto",
            "deepseek/deepseek-v4-flash-0731:batch"})
        # LiteLLM: deepseek-flash (dsh+reasonix) and glob deepseek-v4-flash* (dsh+reasonix)
        # changed; deepseek-v4-pro unchanged. OpenRouter: deepseek-v4-pro (dsh+reasonix)
        # changed; deepseek-flash and deepseek-v4-flash* unchanged; gpt-5 has no book row.
        self.assertEqual(len(proposals), 6)
        pairs = {(p["row_id"], p["source"]["name"]) for p in proposals}
        self.assertEqual(pairs, {
            ("dsh/deepseek-flash", "litellm"),
            ("reasonix/deepseek-flash", "litellm"),
            ("dsh/deepseek-v4-flash", "litellm"),
            ("reasonix/deepseek-v4-flash", "litellm"),
            ("dsh/deepseek-v4-pro", "openrouter"),
            ("reasonix/deepseek-v4-pro", "openrouter"),
        })
        self.assertFalse(any(p["row_id"].endswith("v4-pro") and p["source"]["name"] == "litellm"
                             for p in proposals))       # unchanged, not proposed

    def test_a_proposal_shows_current_proposed_changes_source_and_windows(self):
        proposals = self.proposals()
        flash = next(p for p in proposals
                     if p["row_id"] == "dsh/deepseek-flash"
                     and p["source"]["name"] == "litellm")
        self.assertEqual((flash["adapter"], flash["model"], flash["valid_from"]),
                         ("dsh", "deepseek-flash", "2026-12-16"))
        self.assertEqual(flash["current"]["usd_per_mtok"],
                         {"in": 0.30, "cache_read": 0.006, "out": 1.20})
        self.assertAlmostEqual(flash["proposed"]["usd_per_mtok"]["in"], 0.32, places=9)
        self.assertAlmostEqual(flash["proposed"]["usd_per_mtok"]["cache_read"], 0.007,
                               places=9)
        self.assertAlmostEqual(flash["proposed"]["usd_per_mtok"]["out"], 1.30, places=9)
        self.assertEqual(set(flash["changes"]), {"in", "cache_read", "out"})
        self.assertAlmostEqual(flash["changes"]["in"]["current"], 0.30, places=9)
        self.assertAlmostEqual(flash["changes"]["in"]["proposed"], 0.32, places=9)
        self.assertEqual(flash["source"], {
            "name": "litellm", "url": LITELLM_URL, "as_of": "2026-12-16",
            "upstream_id": "deepseek/deepseek-flash",
        })
        self.assertEqual(flash["vendor_source"],
                         "https://api-docs.deepseek.com/quick_start/pricing")
        # time-of-day windows of the current row are preserved on the proposed row
        self.assertEqual(len(flash["proposed"]["windows"]), 2)
        self.assertEqual(flash["proposed"]["windows"][1]["multiplier"], 0.5)

    def test_an_unchanged_rate_is_not_a_proposal(self):
        proposals = self.proposals()
        flash = next(p for p in proposals
                     if p["row_id"] == "dsh/deepseek-flash"
                     and p["source"]["name"] == "litellm")
        self.assertEqual(flash["proposed"]["usd_per_mtok"],
                         {"in": 0.32, "cache_read": 0.007, "out": 1.30})
        # OpenRouter reports deepseek-flash at the current default rates: no proposal.
        self.assertFalse(any(p["row_id"] == "dsh/deepseek-flash"
                             and p["source"]["name"] == "openrouter"
                             for p in proposals))


    def test_a_custom_provider_adapter_map_and_a_new_rate_kind(self):
        current = row(model="custom-model", adapter="mybot",
                      rates={"in": 0.1, "out": 0.2})
        changed = self.pc.parse_litellm({"acme/custom-model": {
            "input_cost_per_token": 0.0000001, "output_cost_per_token": 0.0000003,
            "cache_creation_input_token_cost": 0.00000005}},
            as_of="2026-12-16")
        self.assertEqual(self.pc.diff_prices(single_book(current), changed), [])
        proposals = self.pc.diff_prices(
            single_book(current), changed, adapters={"acme": ("mybot",)})
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(set(proposal["changes"]), {"out", "cache_write"})
        self.assertIsNone(proposal["changes"]["cache_write"]["current"])
        accepted = self.pc.accept_diff(proposals, [proposal["proposal_id"]])
        self.assertAlmostEqual(accepted[0]["value"]["usd_per_mtok"]["cache_write"], 0.05,
                               places=9)

    def test_check_prices_accepts_either_source_alone(self):
        only_litellm = self.pc.check_prices(
            self.book, litellm=self.litellm["payload"], as_of="2026-12-16",
            litellm_source=self.litellm["source"])
        self.assertEqual(len(only_litellm), 4)
        self.assertTrue(all(p["source"]["name"] == "litellm" for p in only_litellm))
        only_openrouter = self.pc.check_prices(
            self.book, openrouter=self.openrouter["payload"], as_of="2026-12-16",
            openrouter_source=self.openrouter["source"])
        self.assertEqual(len(only_openrouter), 2)
        self.assertTrue(all(p["source"]["name"] == "openrouter"
                            for p in only_openrouter))


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.pc = price_check_module()
        self.book = prices_mod.load_defaults()
        self.litellm = fixture(LITELLM_FIXTURE)
        self.openrouter = fixture(OPENROUTER_FIXTURE)
        self.proposals = self.pc.check_prices(
            self.book, litellm=self.litellm["payload"],
            openrouter=self.openrouter["payload"], as_of="2026-12-16",
            litellm_source=self.litellm["source"],
            openrouter_source=self.openrouter["source"])
        self.flash = next(p for p in self.proposals
                          if p["row_id"] == "dsh/deepseek-flash"
                          and p["source"]["name"] == "litellm")
        self.pro = next(p for p in self.proposals
                        if p["row_id"] == "dsh/deepseek-v4-pro"
                        and p["source"]["name"] == "openrouter")

    def test_nothing_is_applied_without_acceptance_and_only_accepted_rows_become_writes(self):
        before = [item.to_dict() for item in self.book.prices]
        self.assertEqual(self.pc.accept_diff(self.proposals, []), [])
        self.assertEqual([item.to_dict() for item in self.book.prices], before)
        accepted = self.pc.accept_diff(self.proposals, [self.flash["proposal_id"]])
        self.assertEqual(len(accepted), 1)
        change = accepted[0]
        self.assertEqual(change["proposal_id"], self.flash["proposal_id"])
        self.assertEqual(change["key"], "prices/dsh/deepseek-flash@2026-12-16")
        value = change["value"]
        self.assertEqual((value["id"], value["adapter"], value["model"],
                          value["valid_from"]), ("dsh/deepseek-flash", "dsh",
                                                 "deepseek-flash", "2026-12-16"))
        self.assertAlmostEqual(value["usd_per_mtok"]["in"], 0.32, places=9)
        self.assertEqual(value["source"], LITELLM_URL)
        self.assertEqual(value["as_of"], "2026-12-16")
        self.assertEqual(len(value["windows"]), 2)
        # the accepted write round-trips as a valid price row
        saved = prices_mod.PriceRow.from_dict(value, id=value["id"],
                                              valid_from=value["valid_from"])
        self.assertAlmostEqual(saved.usd_per_mtok["out"], 1.30, places=9)
        # the book itself is untouched; applying is the caller's explicit store write
        self.assertEqual([item.to_dict() for item in self.book.prices], before)

    def test_each_accepted_row_is_independent_and_unknown_ids_are_refused(self):
        accepted = self.pc.accept_diff(
            self.proposals, [self.flash["proposal_id"], self.pro["proposal_id"]])
        self.assertEqual({change["key"] for change in accepted}, {
            "prices/dsh/deepseek-flash@2026-12-16",
            "prices/dsh/deepseek-v4-pro@2026-12-16",
        })
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff(self.proposals, ["not-a-proposal"])

    def test_two_sources_disagreeing_on_one_row_cannot_both_be_accepted(self):
        current = row()
        book = single_book(current)
        litellm = {"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.0000004, "output_cost_per_token": 0.0000015,
            "litellm_provider": "deepseek", "mode": "chat"}}
        openrouter = {"data": [{
            "id": "deepseek/deepseek-flash",
            "pricing": {"prompt": "0.0000005", "completion": "0.0000016"}}]}
        proposals = self.pc.check_prices(book, litellm=litellm, openrouter=openrouter,
                                         as_of="2026-12-16")
        self.assertEqual(len(proposals), 2)
        ids = [p["proposal_id"] for p in proposals]
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff(proposals, ids)
        one = self.pc.accept_diff(proposals, [ids[0]])
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["key"], "prices/dsh/deepseek-flash@2026-12-16")


    def test_a_single_string_id_and_bad_proposal_shapes(self):
        one = self.pc.accept_diff(self.proposals, self.flash["proposal_id"])
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["key"], "prices/dsh/deepseek-flash@2026-12-16")
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff(["not-a-mapping"], ["x"])
        duplicate = [{**self.flash, "proposal_id": "same"},
                     {**self.flash, "proposal_id": "same"}]
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff(duplicate, ["same"])
        no_rates = {**self.flash, "proposal_id": "no-rates",
                    "proposed": {**self.flash["proposed"]}}
        del no_rates["proposed"]["usd_per_mtok"]
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff([no_rates], ["no-rates"])
        bad_row = {**self.flash, "proposal_id": "bad-row", "row_id": "bad id!"}
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff([bad_row], ["bad-row"])

    def test_a_proposal_without_an_id_or_windows_is_handled(self):
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.accept_diff([{"row_id": "x"}], ["anything"])
        bare = {**self.flash, "proposal_id": "bare",
                "proposed": {key: value for key, value in self.flash["proposed"].items()
                             if key != "windows"}}
        accepted = self.pc.accept_diff([bare], ["bare"])
        self.assertFalse(accepted[0]["value"].get("windows"))

    def test_identical_accepted_proposals_merge_into_one_write(self):
        first = {**self.flash, "proposal_id": "same-a"}
        second = {**self.flash, "proposal_id": "same-b"}
        accepted = self.pc.accept_diff([first, second], ["same-a", "same-b"])
        self.assertEqual(len(accepted), 1)


class PreservationTests(unittest.TestCase):
    def setUp(self):
        self.pc = price_check_module()

    def test_kinds_the_upstream_omits_are_kept_and_windows_are_preserved(self):
        current = row(rates={"in": 0.30, "cache_read": 0.006, "cache_write": 0.01,
                             "out": 1.20},
                      windows=[{"name": "peak", "days": "Mon-Fri",
                                "hours": ["01:00-04:00"], "multiplier": 1.0},
                               {"name": "off-peak", "default": True, "multiplier": 0.5}])
        upstream = self.pc.parse_litellm({"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.0000004, "output_cost_per_token": 0.0000015,
            "litellm_provider": "deepseek", "mode": "chat"}}, as_of="2026-12-16")
        proposals = self.pc.diff_prices(single_book(current), upstream)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(set(proposal["changes"]), {"in", "out"})   # omitted kinds unchanged
        self.assertAlmostEqual(proposal["proposed"]["usd_per_mtok"]["cache_read"], 0.006,
                               places=9)
        self.assertAlmostEqual(proposal["proposed"]["usd_per_mtok"]["cache_write"], 0.01,
                               places=9)
        accepted = self.pc.accept_diff(proposals, [proposal["proposal_id"]])
        value = accepted[0]["value"]
        self.assertAlmostEqual(value["usd_per_mtok"]["in"], 0.4, places=9)
        self.assertAlmostEqual(value["usd_per_mtok"]["out"], 1.5, places=9)
        self.assertAlmostEqual(value["usd_per_mtok"]["cache_read"], 0.006, places=9)
        self.assertAlmostEqual(value["usd_per_mtok"]["cache_write"], 0.01, places=9)
        self.assertEqual(len(value["windows"]), 2)
        self.assertEqual(value["windows"][0]["name"], "peak")

    def test_an_upstream_older_than_the_current_row_is_ignored(self):
        current = row(valid_from="2026-12-14")
        upstream = self.pc.parse_litellm({"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.0000004, "output_cost_per_token": 0.0000015,
            "litellm_provider": "deepseek", "mode": "chat"}}, as_of="2026-12-01")
        self.assertEqual(self.pc.diff_prices(single_book(current), upstream), [])


    def test_only_the_newest_row_of_an_id_is_diffed(self):
        from tests.test_desk_price_check import row as make_row
        old = make_row(valid_from="2026-12-01",
                       rates={"in": 0.50, "cache_write": 0.09, "out": 2.00},
                       windows=[{"name": "old", "multiplier": 1.0}])
        new = make_row(valid_from="2026-12-14",
                       rates={"in": 0.30, "cache_read": 0.006, "out": 1.20},
                       windows=[{"name": "peak", "days": "Mon-Fri",
                                 "hours": ["01:00-04:00"], "multiplier": 1.0},
                                {"name": "off-peak", "default": True, "multiplier": 0.5}])
        book = prices_mod.PriceBook((), (old, new))
        same = self.pc.parse_litellm({"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.0000003,
            "cache_read_input_token_cost": 0.000000006,
            "output_cost_per_token": 0.0000012,
            "litellm_provider": "deepseek", "mode": "chat"}}, as_of="2026-12-16")
        self.assertEqual(self.pc.diff_prices(book, same), [])
        changed = self.pc.parse_litellm({"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.00000032,
            "cache_read_input_token_cost": 0.000000007,
            "output_cost_per_token": 0.0000013,
            "litellm_provider": "deepseek", "mode": "chat"}}, as_of="2026-12-16")
        proposals = self.pc.diff_prices(book, changed)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(proposal["current"]["valid_from"], "2026-12-14")
        self.assertAlmostEqual(proposal["current"]["usd_per_mtok"]["in"], 0.30, places=9)
        self.assertEqual(set(proposal["changes"]), {"in", "cache_read", "out"})
        self.assertNotIn("cache_write", proposal["proposed"]["usd_per_mtok"])
        self.assertEqual([w["name"] for w in proposal["proposed"]["windows"]],
                         ["peak", "off-peak"])
        accepted = self.pc.accept_diff([proposal], [proposal["proposal_id"]])
        self.assertEqual(accepted[0]["key"],
                         "prices/dsh/deepseek-flash@2026-12-16")
        # the book need not deliver its rows sorted: newest still wins
        unsorted = prices_mod.PriceBook((), (new, old))
        self.assertEqual(self.pc.diff_prices(unsorted, same), [])
        unsorted_proposals = self.pc.diff_prices(unsorted, changed)
        self.assertEqual(len(unsorted_proposals), 1)
        self.assertEqual(unsorted_proposals[0]["current"]["valid_from"], "2026-12-14")

    def test_a_same_day_upstream_never_rewrites_the_existing_row_key(self):
        current = row(valid_from="2026-12-14")
        same_day = self.pc.parse_litellm({"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.0000005,
            "output_cost_per_token": 0.000002,
            "litellm_provider": "deepseek", "mode": "chat"}}, as_of="2026-12-14")
        self.assertEqual(self.pc.diff_prices(single_book(current), same_day), [])
        next_day = self.pc.parse_litellm({"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.0000005,
            "output_cost_per_token": 0.000002,
            "litellm_provider": "deepseek", "mode": "chat"}}, as_of="2026-12-15")
        proposals = self.pc.diff_prices(single_book(current), next_day)
        self.assertEqual(len(proposals), 1)
        self.assertGreater(proposals[0]["valid_from"], current.valid_from)

    def test_openrouter_variants_are_skipped_not_matched_to_glob_rows(self):
        current = prices_mod.PriceRow.from_dict({
            "id": "dsh/deepseek-v4-flash", "adapter": "dsh",
            "model": "deepseek-v4-flash*", "valid_from": "2026-12-14",
            "usd_per_mtok": {"in": 0.30, "cache_read": 0.006, "out": 1.20},
            "source": "https://api-docs.deepseek.com/quick_start/pricing",
            "as_of": "2026-12-14"})
        payload = {"data": [{
            "id": "deepseek/deepseek-v4-flash-0731:batch",
            "pricing": {"prompt": "0.00000015", "completion": "0.0000006"}}]}
        parsed = self.pc.parse_openrouter(payload, as_of="2026-12-16")
        self.assertEqual(len(parsed), 0)
        self.assertEqual(parsed.skipped[0]["upstream_id"],
                         "deepseek/deepseek-v4-flash-0731:batch")
        self.assertIn("variant", parsed.skipped[0]["reason"])
        self.assertEqual(self.pc.diff_prices(single_book(current), parsed), [])

    def test_openrouter_cache_read_key_precedence(self):
        parsed = self.pc.parse_openrouter({"data": [{
            "id": "deepseek/deepseek-flash",
            "pricing": {"prompt": "0.0000003", "completion": "0.0000012",
                        "input_cache_read": "0.000000006",
                        "cache_read": "0.000000099"}}]}, as_of="2026-12-16")
        self.assertEqual(len(parsed), 1)
        self.assertAlmostEqual(parsed[0].usd_per_mtok["cache_read"], 0.006, places=9)


    def test_a_glob_row_prefers_the_source_base_model_over_dated_snapshots(self):
        current = prices_mod.PriceRow.from_dict({
            "id": "dsh/deepseek-v4-flash", "adapter": "dsh",
            "model": "deepseek-v4-flash*", "valid_from": "2026-12-14",
            "usd_per_mtok": {"in": 0.30, "cache_read": 0.006, "out": 1.20},
            "source": "https://api-docs.deepseek.com/quick_start/pricing",
            "as_of": "2026-12-14"})
        payload = {"data": [
            {"id": "deepseek/deepseek-v4-flash",
             "pricing": {"prompt": "0.0000003", "completion": "0.0000012",
                         "input_cache_read": "0.000000006"}},
            {"id": "deepseek/deepseek-v4-flash-0731",
             "pricing": {"prompt": "0.00000009", "completion": "0.00000036"}},
            {"id": "deepseek/deepseek-v4-flash-vision-exp",
             "pricing": {"prompt": "0.0000002156", "completion": "0.0000008"}},
        ]}
        parsed = self.pc.parse_openrouter(payload, as_of="2026-12-16")
        self.assertEqual(len(parsed), 3)
        # base model matches the current rates: no snapshot proposal is offered
        self.assertEqual(self.pc.diff_prices(single_book(current), parsed), [])
        # a changed base model yields exactly one proposal with the base rate
        changed_payload = {"data": [
            {"id": "deepseek/deepseek-v4-flash",
             "pricing": {"prompt": "0.0000004", "completion": "0.0000015"}},
            {"id": "deepseek/deepseek-v4-flash-0731",
             "pricing": {"prompt": "0.00000009", "completion": "0.00000036"}},
            {"id": "deepseek/deepseek-v4-flash-vision-exp",
             "pricing": {"prompt": "0.0000002156", "completion": "0.0000008"}},
        ]}
        changed = self.pc.parse_openrouter(changed_payload, as_of="2026-12-16")
        proposals = self.pc.diff_prices(single_book(current), changed)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["source"]["upstream_id"],
                         "deepseek/deepseek-v4-flash")
        self.assertAlmostEqual(proposals[0]["proposed"]["usd_per_mtok"]["in"], 0.4,
                               places=9)

    def test_preferred_model_match_accepts_only_the_exact_base_before_a_trailing_star(self):
        cases = [
            ("foo*", "foo", True),
            ("foo*", "foo-0731", False),
            ("foo*", "foo*", False),
            ("*", "foo", False),
            ("claude-*-sonnet", "claude-3-5-sonnet", False),
            # a literal wildcard model id is still the exact base of a trailing-star pattern
            ("claude-*-sonnet*", "claude-*-sonnet", True),
            ("foo?", "foo", False),
            ("foox", "foo", False),
            ("foo", "foo", False),
        ]
        for pattern, model, expected in cases:
            with self.subTest(pattern=pattern, model=model):
                self.assertIs(self.pc._preferred_model_match(pattern, model), expected)

    def test_an_inner_wildcard_glob_row_still_lists_every_match(self):
        current = prices_mod.PriceRow.from_dict({
            "id": "claude/claude-sonnet", "adapter": "claude",
            "model": "claude-*-sonnet", "valid_from": "2026-12-14",
            "usd_per_mtok": {"in": 0.30, "out": 1.20},
            "source": "https://www.anthropic.com/pricing",
            "as_of": "2026-12-14"})
        payload = {"data": [
            {"id": "anthropic/claude-3-5-sonnet",
             "pricing": {"prompt": "0.0000004", "completion": "0.0000015"}},
            {"id": "anthropic/claude-3-7-sonnet",
             "pricing": {"prompt": "0.0000005", "completion": "0.0000016"}},
        ]}
        parsed = self.pc.parse_openrouter(payload, as_of="2026-12-16")
        proposals = self.pc.diff_prices(single_book(current), parsed)
        self.assertEqual([p["source"]["upstream_id"] for p in proposals],
                         ["anthropic/claude-3-5-sonnet",
                          "anthropic/claude-3-7-sonnet"])
        # both target the same row key with different rates: accept_diff refuses both
        with self.assertRaises(self.pc.PriceCheckError) as caught:
            self.pc.accept_diff(proposals, [p["proposal_id"] for p in proposals])
        self.assertIn("conflicting accepted proposals", str(caught.exception))

    def test_a_glob_row_without_a_base_model_entry_offers_all_its_snapshots(self):
        current = prices_mod.PriceRow.from_dict({
            "id": "dsh/deepseek-v4-flash", "adapter": "dsh",
            "model": "deepseek-v4-flash*", "valid_from": "2026-12-14",
            "usd_per_mtok": {"in": 0.30, "cache_read": 0.006, "out": 1.20},
            "source": "https://api-docs.deepseek.com/quick_start/pricing",
            "as_of": "2026-12-14"})
        payload = {"data": [
            {"id": "deepseek/deepseek-v4-flash-0731",
             "pricing": {"prompt": "0.00000009", "completion": "0.00000036"}},
            {"id": "deepseek/deepseek-v4-flash-vision-exp",
             "pricing": {"prompt": "0.0000002156", "completion": "0.0000008"}},
        ]}
        parsed = self.pc.parse_openrouter(payload, as_of="2026-12-16")
        proposals = self.pc.diff_prices(single_book(current), parsed)
        self.assertEqual([p["source"]["upstream_id"] for p in proposals],
                         ["deepseek/deepseek-v4-flash-0731",
                          "deepseek/deepseek-v4-flash-vision-exp"])

    def test_a_lone_star_glob_row_offers_every_match(self):
        current = prices_mod.PriceRow.from_dict({
            "id": "dsh/all-models", "adapter": "dsh", "model": "*",
            "valid_from": "2026-12-14",
            "usd_per_mtok": {"in": 0.30, "out": 1.20},
            "source": "https://api-docs.deepseek.com/quick_start/pricing",
            "as_of": "2026-12-14"})
        payload = {"data": [
            {"id": "deepseek/deepseek-flash",
             "pricing": {"prompt": "0.0000004", "completion": "0.0000015"}},
            {"id": "deepseek/deepseek-v4-pro",
             "pricing": {"prompt": "0.0000015", "completion": "0.0000045"}},
        ]}
        parsed = self.pc.parse_openrouter(payload, as_of="2026-12-16")
        proposals = self.pc.diff_prices(single_book(current), parsed)
        self.assertEqual([p["source"]["upstream_id"] for p in proposals],
                         ["deepseek/deepseek-flash", "deepseek/deepseek-v4-pro"])


class SkippedEntryTests(unittest.TestCase):
    def setUp(self):
        self.pc = price_check_module()

    def test_litellm_skips_incomplete_and_unpriceable_entries_and_keeps_the_good_ones(self):
        payload = {
            "sample_spec": {"litellm_provider": "example"},
            "deepseek/good": {"input_cost_per_token": 0.0000003,
                              "output_cost_per_token": 0.0000012,
                              "litellm_provider": "deepseek", "mode": "chat"},
            "twelvelabs/single": {"input_cost_per_token": 0.0000002,
                                  "litellm_provider": "twelvelabs", "mode": "chat"},
            "deepseek/sentinel": {"input_cost_per_token": -1,
                                  "output_cost_per_token": 0.000001,
                                  "litellm_provider": "deepseek", "mode": "chat"},
            "plainmodel": {"input_cost_per_token": 0.0000001,
                           "output_cost_per_token": 0.0000002},
            "deepseek/": {"input_cost_per_token": 0.0000001,
                          "output_cost_per_token": 0.0000002,
                          "litellm_provider": "deepseek"},
        }
        parsed = self.pc.parse_litellm(payload, as_of="2026-12-16")
        self.assertEqual([entry.upstream_id for entry in parsed],
                         ["deepseek/good"])
        skipped = {item["upstream_id"]: item["reason"] for item in parsed.skipped}
        self.assertNotIn("sample_spec", skipped)
        self.assertEqual(set(skipped), {"twelvelabs/single", "deepseek/sentinel",
                                        "plainmodel", "deepseek/"})
        self.assertIn("missing", skipped["twelvelabs/single"])
        self.assertIn("-1", skipped["deepseek/sentinel"])
        self.assertIn("provider/model", skipped["plainmodel"])
        # a list where every entry is skipped is reported, not refused
        only_skipped = self.pc.parse_litellm({
            "twelvelabs/single": {"input_cost_per_token": 0.0000002,
                                  "litellm_provider": "twelvelabs",
                                  "mode": "chat"}}, as_of="2026-12-16")
        self.assertEqual((len(only_skipped), len(only_skipped.skipped)), (0, 1))

    def test_openrouter_skips_sentinel_variant_and_incomplete_entries(self):
        payload = {"data": [
            {"id": "deepseek/good", "pricing": {"prompt": "0.0000003",
                                                "completion": "0.0000012"}},
            {"id": "openrouter/auto", "pricing": {"prompt": "-1",
                                                  "completion": "-1"}},
            {"id": "deepseek/variant:tee",
             "pricing": {"prompt": "0.0000001", "completion": "0.0000002"}},
            {"id": "deepseek/incomplete", "pricing": {"prompt": "0.0000003"}},
        ]}
        parsed = self.pc.parse_openrouter(payload, as_of="2026-12-16")
        self.assertEqual([entry.upstream_id for entry in parsed],
                         ["deepseek/good"])
        skipped = {item["upstream_id"]: item["reason"] for item in parsed.skipped}
        self.assertEqual(set(skipped), {"openrouter/auto", "deepseek/variant:tee",
                                        "deepseek/incomplete"})
        self.assertIn("-1", skipped["openrouter/auto"])
        self.assertIn("variant", skipped["deepseek/variant:tee"])
        self.assertIn("missing", skipped["deepseek/incomplete"])
        only_skipped = self.pc.parse_openrouter(
            {"data": [{"id": "openrouter/auto",
                       "pricing": {"prompt": "-1", "completion": "-1"}}]},
            as_of="2026-12-16")
        self.assertEqual((len(only_skipped), len(only_skipped.skipped)), (0, 1))


class MalformedUpstreamTests(unittest.TestCase):
    def setUp(self):
        self.pc = price_check_module()

    def test_malformed_litellm_payloads_are_refused(self):
        cases = [
            ("{not-json", "bad JSON"),
            ([], "top-level list"),
            ({"m/x": "not-an-object"}, "non-object entry"),
            ({"m/x": {"input_cost_per_token": -2, "output_cost_per_token": 2e-6}},
             "negative rate"),
            ({"m/x": {"input_cost_per_token": "free", "output_cost_per_token": 2e-6}},
             "non-numeric rate"),
            ({"m/x": {"input_cost_per_token": True, "output_cost_per_token": 2e-6}},
             "boolean rate"),
            ({"m/x": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6,
                      "cache_read_input_token_cost": -3}}, "negative cache rate"),
            ({"deepseek/good": {"input_cost_per_token": 1e-6,
                                "output_cost_per_token": 2e-6,
                                "litellm_provider": "deepseek"},
              "deepseek/bad": "not-an-object"}, "bad entry among valid"),
            ({"m/x": {"input_cost_per_token": float("nan"),
                      "output_cost_per_token": 2e-6}}, "non-finite rate"),
            ({"m/x": {"input_cost_per_token": [1e-6],
                      "output_cost_per_token": 2e-6}}, "list rate"),
            ({}, "no priced entries"),
        ]
        for payload, label in cases:
            with self.subTest(label), self.assertRaises(self.pc.PriceCheckError):
                self.pc.parse_litellm(payload, as_of="2026-12-16")

    def test_malformed_openrouter_payloads_are_refused(self):
        cases = [
            ("{not-json", "bad JSON"),
            ([], "top-level list"),
            ({}, "missing data list"),
            ({"data": "nope"}, "data not a list"),
            ({"data": []}, "empty data"),
            ({"data": ["bad"]}, "non-object model"),
            ({"data": [{"pricing": {"prompt": "1", "completion": "2"}}]}, "missing id"),
            ({"data": [{"id": "", "pricing": {"prompt": "1", "completion": "2"}}]},
             "empty id"),
            ({"data": [{"id": "deepseek/", "pricing": {"prompt": "1",
                                                       "completion": "2"}}]},
             "missing model in id"),
            ({"data": [{"id": "no-slash",
                        "pricing": {"prompt": "1", "completion": "2"}}]},
             "id without provider"),
            ({"data": [{"id": "deepseek/x", "pricing": "free"}]}, "pricing not object"),
            ({"data": [{"id": "deepseek/x", "pricing": None}]}, "pricing null"),
            ({"data": [{"id": "deepseek/x",
                        "pricing": {"prompt": "free", "completion": "2"}}]},
             "non-numeric price"),
            ({"data": [{"id": "deepseek/x",
                        "pricing": {"prompt": "-2", "completion": "2"}}]},
             "negative price"),
        ]
        for payload, label in cases:
            with self.subTest(label), self.assertRaises(self.pc.PriceCheckError):
                self.pc.parse_openrouter(payload, as_of="2026-12-16")
        for bad_id in ("no-slash", "deepseek/"):
            with self.subTest(id=bad_id), self.assertRaisesRegex(
                    self.pc.PriceCheckError, r"expected <provider>/<model>"):
                self.pc.parse_openrouter(
                    {"data": [{"id": bad_id,
                               "pricing": {"prompt": "1", "completion": "2"}}]},
                    as_of="2026-12-16")

    def test_one_bad_entry_refuses_the_whole_upstream(self):
        good = {"deepseek/deepseek-flash": {
            "input_cost_per_token": 0.00000032, "output_cost_per_token": 0.0000013,
            "litellm_provider": "deepseek", "mode": "chat"}}
        bad = dict(good)
        bad["deepseek/broken"] = {"input_cost_per_token": -2,
                                  "output_cost_per_token": 0.000001,
                                  "litellm_provider": "deepseek"}
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.parse_litellm(bad, as_of="2026-12-16")

    def test_non_object_payloads_are_refused(self):
        for bad in (None, 123, b"\xff\xfe", "[]"):
            with self.subTest(bad=bad), self.assertRaises(self.pc.PriceCheckError):
                self.pc.parse_litellm(bad, as_of="2026-12-16")
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.diff_prices(single_book(row()), ["not-upstream"])

    def test_bad_as_of_and_source_are_refused(self):
        payload = {"deepseek/x": {"input_cost_per_token": 1e-6,
                                  "output_cost_per_token": 2e-6,
                                  "litellm_provider": "deepseek"}}
        for bad in ("2026-13-01", "16-12-2026", "not-a-date", ""):
            with self.subTest(as_of=bad), self.assertRaises(self.pc.PriceCheckError):
                self.pc.parse_litellm(payload, as_of=bad)
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.parse_litellm(payload, as_of="2026-12-16", source="file:///tmp/prices")
        with self.assertRaises(self.pc.PriceCheckError):
            self.pc.check_prices(single_book(row()), as_of="2026-12-16")  # no payloads


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
