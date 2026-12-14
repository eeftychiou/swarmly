"""The price book: accounts, prices with history and windows, /price and /account (#698).

What these pin: the shipped defaults cite recorded source fixtures (no live fetch), matching
picks the account / exact-or-longest-glob / latest valid_from / UTC window, the store
overrides and tombstones overlay the defaults, and the admin commands validate and write.
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import re
import tempfile
import types
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram.commands import is_command_reply
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config, run

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "prices"


def at(year, month, day, hour=0, minute=0):
    return datetime.datetime(year, month, day, hour, minute,
                             tzinfo=datetime.timezone.utc).timestamp()


class FakeStore:
    """A tiny shared store for price-book overrides and command writes."""

    ready = True

    def __init__(self, data=None):
        self.data = dict(data or {})

    def keys(self, prefix=""):
        return sorted(key for key in self.data if key.startswith(prefix))

    def read(self, key):
        return self.data.get(key)

    async def write(self, key, value):
        self.data[key] = value
        return types.SimpleNamespace(applied=True, key=key, reason="")


class PriceKeyTests(unittest.TestCase):
    def test_account_and_price_keys_are_anyones_to_write(self):
        key = K.price("dsh/deepseek-v4-pro", "2026-12-01")
        self.assertEqual(key, "prices/dsh/deepseek-v4-pro@2026-12-01")
        self.assertEqual(K.account("deepseek-api"), "accounts/deepseek-api")
        self.assertEqual(K.account_of("accounts/deepseek-api"), "deepseek-api")
        self.assertEqual(K.price_of(key), ("dsh/deepseek-v4-pro", "2026-12-01"))
        self.assertIsNone(K.account_of("accounts/"))
        self.assertIsNone(K.price_of("prices/dsh/deepseek-v4-pro"))
        self.assertTrue(K.valid("accounts/deepseek-api"))
        self.assertTrue(K.valid(key))
        self.assertFalse(K.valid("prices/x@not-a-date"))
        self.assertEqual(K.owner("accounts/deepseek-api"), K.ANYONE)
        self.assertEqual(K.owner(key), K.ANYONE)


class ShippedDefaultsTests(unittest.TestCase):
    def book(self):
        from swarmly.telegram.prices import load_defaults
        return load_defaults()

    def recording(self):
        """Parse the recorded DeepSeek pricing page (fetched 2026-12-14), no live fetch."""
        text = (FIXTURES / "deepseek-pricing-2026-12-14.md").read_text(encoding="utf-8")
        source = re.search(r"^Page:\s*(\S+)", text, re.M).group(1)
        fetched = re.search(r"^Fetched:\s*(\S+)", text, re.M).group(1)
        models = []
        rates = {"PEAK": {}, "OFF-PEAK": {}}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("|"):
                continue
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if cells[0] == "MODEL":
                models = [cell.split("(")[0].strip() for cell in cells[1:]]
                continue
            if not cells[0].startswith("1M "):
                continue
            if "CACHE HIT" in cells[0]:
                kind = "cache_read"
            elif "CACHE MISS" in cells[0]:
                kind = "in"
            elif "OUTPUT TOKENS" in cells[0]:
                kind = "out"
            else:
                continue
            for model, cell in zip(models, cells[2:]):
                rates[cells[1]].setdefault(model, {})[kind] = float(cell.lstrip("$"))
        self.assertIn("Off-peak rates are half of the peak rates", text)
        off_multiplier = 0.5
        peak_text = re.search(r"Peak hours are (.+?) UTC, Monday through Friday", text, re.S)
        self.assertIsNotNone(peak_text)
        hours = [f"{start}-{end}" for start, end in
                 re.findall(r"(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})", peak_text.group(1))]
        legacy = sorted(set(re.findall(r"`(deepseek-v4-flash[^`]*)`", text)))
        self.assertIn("Chinese public holidays", text)
        for model in models:
            self.assertEqual(rates["OFF-PEAK"][model],
                             {kind: round(value * off_multiplier, 6)
                              for kind, value in rates["PEAK"][model].items()})
        return {"source": source, "fetched": fetched, "models": models,
                "peak": rates["PEAK"], "off_peak": rates["OFF-PEAK"],
                "off_multiplier": off_multiplier, "hours": hours, "days": "Mon-Fri",
                "legacy": legacy}

    def test_every_default_account_and_price_row_cites_a_source_and_as_of(self):
        book = self.book()
        self.assertTrue(book.accounts)
        self.assertTrue(book.prices)
        for account in book.accounts:
            self.assertTrue(account.source, f"account {account.id} has no source")
            self.assertTrue(account.as_of, f"account {account.id} has no as_of")
        for row in book.prices:
            self.assertTrue(row.source, f"price row {row.key} has no source")
            self.assertTrue(row.as_of, f"price row {row.key} has no as_of")

    def test_every_shipped_row_matches_its_recorded_page(self):
        """No live fetch: the recorded page is the authority every row is derived from."""
        from swarmly.telegram.prices import _day_numbers, _hour_ranges
        book = self.book()
        page = self.recording()
        plans = json.loads((FIXTURES / "plan-fees.json").read_text(encoding="utf-8"))
        for row in book.prices:
            self.assertEqual(row.source, page["source"], row.key)
            self.assertEqual(row.as_of, page["fetched"], row.key)
            if row.model in page["models"]:
                expected_rates = page["peak"][row.model]
            else:
                matched = [name for name in page["legacy"]
                           if fnmatch.fnmatchcase(name, row.model)]
                self.assertTrue(matched, row.key)
                expected_rates = page["peak"]["deepseek-flash"]
            self.assertEqual(row.usd_per_mtok, expected_rates, row.key)
            self.assertEqual(len(row.windows), 2, row.key)
            peak = next(window for window in row.windows if not window.default)
            off_peak = next(window for window in row.windows if window.default)
            self.assertEqual((peak.name, peak.multiplier, peak.days, peak.hours),
                             ("peak", 1.0, _day_numbers(page["days"]),
                              _hour_ranges(page["hours"])), row.key)
            self.assertEqual((off_peak.name, off_peak.multiplier,
                              off_peak.days, off_peak.hours),
                             ("off-peak", page["off_multiplier"], (), ()), row.key)
        for adapter in ("dsh", "reasonix"):
            for model in page["models"] + page["legacy"]:
                self.assertIsNotNone(book.price_for(adapter, model, at(2026, 12, 14)),
                                     f"{adapter} {model}")
        metered = book.account_for("DeepSeek")
        self.assertEqual((metered.id, metered.source, metered.as_of),
                         ("deepseek-api", page["source"], page["fetched"]))
        for account in book.accounts:
            if account.billing == "plan":
                entry = plans["accounts"][account.id]
                self.assertEqual(account.source, entry["source"], account.id)
                self.assertEqual(account.as_of, plans["as_of"], account.id)
                self.assertEqual(account.fee_usd_month, entry["fee_usd_month"], account.id)

    def test_a_default_row_without_a_source_or_as_of_is_refused(self):
        from swarmly.telegram.prices import PriceBookError, load_defaults

        def yaml_text(*, account_source=True, account_as_of=True,
                      price_source=True, price_as_of=True):
            text = "accounts:\n  team:\n    billing: metered\n    bots: [A]\n"
            if account_source:
                text += "    source: https://example.com/prices\n"
            if account_as_of:
                text += "    as_of: 2026-12-08\n"
            text += ("prices:\n  - id: x/m\n    adapter: x\n    model: m\n"
                     "    valid_from: 2026-12-01\n"
                     "    usd_per_mtok: {in: 1.0, out: 2.0}\n")
            if price_source:
                text += "    source: https://example.com/prices\n"
            if price_as_of:
                text += "    as_of: 2026-12-08\n"
            return text

        for stanza in ("account", "price"):
            for missing in ("source", "as_of"):
                fields = {"account_source": True, "account_as_of": True,
                          "price_source": True, "price_as_of": True}
                fields[f"{stanza}_{missing}"] = False
                with self.subTest(stanza=stanza, missing=missing), \
                        tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "prices.yaml"
                    path.write_text(yaml_text(**fields), encoding="utf-8")
                    with self.assertRaises(PriceBookError) as caught:
                        load_defaults(path)
                    self.assertIn(missing, str(caught.exception))

    def test_the_shipped_yaml_notes_the_holiday_limitation(self):
        text = (ROOT / "swarmly" / "telegram" / "prices.yaml").read_text(encoding="utf-8")
        self.assertIn("Chinese public holidays", text)
        self.assertIn("over-estimated", text)


class MatchingTests(unittest.TestCase):
    def book(self):
        from swarmly.telegram.prices import PriceBook, PriceRow
        return PriceBook(
            accounts=(),
            prices=(
                PriceRow("t/glob", "test", "gpt-*", "2026-12-01", {"in": 1.0}),
                PriceRow("t/glob4", "test", "gpt-4-*", "2026-12-01", {"in": 2.0}),
                PriceRow("t/exact", "test", "gpt-4-turbo", "2026-11-01", {"in": 3.0}),
                PriceRow("t/old", "test", "claude-*", "2026-11-01", {"in": 4.0}),
                PriceRow("t/new", "test", "claude-*", "2026-12-01", {"in": 5.0}),
            ))

    def test_account_for_matches_an_alias_case_insensitively(self):
        from swarmly.telegram.prices import load_defaults
        book = load_defaults()
        metered = book.account_for("DeepSeek")
        self.assertIsNotNone(metered)
        self.assertEqual((metered.id, metered.billing), ("deepseek-api", "metered"))
        self.assertEqual(book.account_for("reasonix").id, "deepseek-api")
        plan = book.account_for("Claudebot")
        self.assertEqual((plan.id, plan.billing, plan.fee_usd_month),
                         ("claude-max", "plan", 200.0))
        self.assertIsNone(book.account_for("Nobody"))

    def test_exact_beats_glob_and_the_longest_glob_wins(self):
        book = self.book()
        when = at(2026, 12, 15)
        self.assertEqual(book.price_for("test", "gpt-4-turbo", when).id, "t/exact")
        self.assertEqual(book.price_for("test", "gpt-4-mini", when).id, "t/glob4")
        self.assertEqual(book.price_for("test", "gpt-5", when).id, "t/glob")
        self.assertIsNone(book.price_for("other", "gpt-4-mini", when))
        self.assertIsNone(book.price_for("test", "nothing", when))

    def test_history_picks_the_latest_valid_from_not_after_the_turn(self):
        book = self.book()
        self.assertEqual(book.price_for("test", "claude-x", at(2026, 10, 31)), None)
        self.assertEqual(book.price_for("test", "claude-x", at(2026, 11, 1)).id, "t/old")
        self.assertEqual(book.price_for("test", "claude-x", at(2026, 11, 30)).id, "t/old")
        self.assertEqual(book.price_for("test", "claude-x", at(2026, 12, 1)).id, "t/new")
        self.assertEqual(book.price_for("test", "claude-x", at(2027, 1, 1)).id, "t/new")

    def test_windows_match_utc_days_and_hours_and_fall_back_to_default(self):
        from swarmly.telegram.prices import load_defaults, window_for
        row = load_defaults().price_for("dsh", "deepseek-flash", at(2026, 12, 14))
        self.assertIsNotNone(row)
        self.assertEqual(row.windows[0].name, "peak")
        # 2026-12-14 is a Monday; peak hours are 01:00-04:00 and 06:00-10:00 UTC.
        self.assertEqual(window_for(row, at(2026, 12, 14, 1, 0)).name, "peak")
        self.assertEqual(window_for(row, at(2026, 12, 14, 3, 59)).multiplier, 1.0)
        self.assertEqual(window_for(row, at(2026, 12, 14, 4, 0)).name, "off-peak")
        self.assertEqual(window_for(row, at(2026, 12, 14, 5, 0)).name, "off-peak")
        self.assertEqual(window_for(row, at(2026, 12, 14, 6, 0)).multiplier, 1.0)
        self.assertEqual(window_for(row, at(2026, 12, 14, 10, 0)).name, "off-peak")
        # Saturday is not a peak day even in the peak hours.
        self.assertEqual(window_for(row, at(2026, 12, 19, 2, 0)).name, "off-peak")
        # A datetime in another timezone is read in UTC (07:00+05:00 is 02:00 UTC, peak).
        aware = datetime.datetime(2026, 12, 14, 7, 0,
                                  tzinfo=datetime.timezone(datetime.timedelta(hours=5)))
        self.assertEqual(window_for(row, aware).name, "peak")

    def test_a_default_window_listed_first_still_loses_to_an_explicit_window(self):
        from swarmly.telegram.prices import PriceRow, Window, window_for
        row = PriceRow("x/y", "x", "y", "2026-12-01", {"in": 1.0}, windows=(
            Window("base", 1.0, default=True),
            Window("peak", 1.0, days=(0,), hours=((60, 240),)),
        ))
        self.assertEqual(window_for(row, at(2026, 12, 14, 2, 0)).name, "peak")
        self.assertEqual(window_for(row, at(2026, 12, 15, 2, 0)).name, "base")

    def test_a_window_without_days_or_hours_matches_and_wrap_around_hours_work(self):
        from swarmly.telegram.prices import PriceRow, Window, window_for
        row = PriceRow("x/y", "x", "y", "2026-12-01", {"in": 1.0}, windows=(
            Window("night", 0.5, hours=((22 * 60, 2 * 60),)),
            Window("base", 1.0, default=True),
        ))
        self.assertEqual(window_for(row, at(2026, 12, 7, 23, 0)).name, "night")
        self.assertEqual(window_for(row, at(2026, 12, 7, 1, 0)).name, "night")
        self.assertEqual(window_for(row, at(2026, 12, 7, 2, 0)).name, "base")
        self.assertEqual(window_for(row, at(2026, 12, 7, 12, 0)).name, "base")
        plain = PriceRow("x/z", "x", "z", "2026-12-01", {"in": 1.0})
        self.assertEqual(window_for(plain, at(2026, 12, 7, 12, 0)).multiplier, 1.0)


class ValidationAndRoundTripTests(unittest.TestCase):
    def test_every_default_row_round_trips_through_dict(self):
        from swarmly.telegram.prices import Account, PriceRow, load_defaults
        book = load_defaults()
        for account in book.accounts:
            self.assertEqual(Account.from_dict(account.to_dict()), account)
        for row in book.prices:
            again = PriceRow.from_dict(row.to_dict())
            self.assertEqual(again, row)
            self.assertEqual([window.to_dict() for window in again.windows],
                             [window.to_dict() for window in row.windows])

    def test_a_bad_price_row_is_refused(self):
        from swarmly.telegram.prices import PriceBookError, PriceRow
        base = {"id": "x/m", "adapter": "x", "model": "m", "valid_from": "2026-12-01",
                "usd_per_mtok": {"in": 1.0, "out": 2.0}}
        bad = [
            ({"valid_from": "not-a-date"}, "valid_from"),
            ({"adapter": ""}, "adapter"),
            ({"model": ""}, "model"),
            ({"usd_per_mtok": {}}, "usd_per_mtok"),
            ({"usd_per_mtok": {"wat": 1.0}}, "wat"),
            ({"usd_per_mtok": {"in": -1.0}}, "in"),
            ({"usd_per_mtok": {"in": "free"}}, "in"),
            ({"source": "ftp://example.com"}, "source"),
            ({"windows": "peak"}, "windows"),
            ({"windows": [{"name": "p", "multiplier": 1.0, "nope": 1}]}, "nope"),
            ({"windows": [{"multiplier": 1.0}]}, "name"),
            ({"windows": [{"name": "p"}]}, "multiplier"),
            ({"windows": [{"name": "p", "multiplier": 1.0, "days": "Funday"}]}, "day"),
            ({"windows": [{"name": "p", "multiplier": 1.0, "hours": ["25:00-26:00"]}]},
             "hours"),
            ({"windows": [{"name": "p", "multiplier": 1.0, "hours": ["04:00-04:00"]}]},
             "empty"),
            ({"windows": [{"name": "a", "multiplier": 1.0, "default": True},
                          {"name": "b", "multiplier": 0.5, "default": True}]}, "default"),
            ({"windows": [{"name": "p", "multiplier": 1.0, "default": "yes"}]}, "default"),
            ({"extra": 1}, "extra"),
        ]
        for patch, needle in bad:
            data = dict(base, **patch)
            with self.subTest(patch=patch), self.assertRaises(PriceBookError) as caught:
                PriceRow.from_dict(data)
            self.assertIn(needle, str(caught.exception).lower())

    def test_a_bad_account_is_refused(self):
        from swarmly.telegram.prices import Account, PriceBookError
        base = {"id": "team", "billing": "plan", "fee_usd_month": 10.0, "bots": ["A"]}
        bad = [
            ({"billing": "free"}, "billing"),
            ({"fee_usd_month": None}, "fee_usd_month"),
            ({"fee_usd_month": -1}, "fee_usd_month"),
            ({"bots": []}, "bots"),
            ({"billing": "metered"}, "fee_usd_month"),
            ({"source": "not-a-url"}, "source"),
            ({"as_of": "today"}, "as_of"),
            ({"extra": 1}, "extra"),
        ]
        for patch, needle in bad:
            data = dict(base, **patch)
            with self.subTest(patch=patch), self.assertRaises(PriceBookError) as caught:
                Account.from_dict(data)
            self.assertIn(needle, str(caught.exception).lower())

    def test_command_edge_refusals_do_not_raise(self):
        from swarmly.telegram.prices import price_command, account_command, load_defaults
        book = load_defaults()
        for args in (["remove", "dsh/deepseek-flash@not-a-date"],
                     ["remove", "dsh/deepseek-flash", "not-a-date"],
                     ["remove", "dsh/nothing@2026-12-01"],
                     ["show", "dsh/nothing"],
                     ["show", "dsh/deepseek-flash@not-a-date"],
                     ["set", "x/y", "model=m", "valid_from=2026-12-01", "in=1",
                      "windows=nope"],
                     ["set", "x/y", "model=m", "valid_from=not-a-date", "in=1"],
                     ["set", "xy", "valid_from=2026-12-01", "in=1"],
                     ["set", "xy", "adapter=x", "model=m", "valid_from=2026-12-01"],
                     ["set", "x/y", "adapter=x", "model=m", "valid_from=2026-12-01",
                      "in=1", "bogus=2"]):
            with self.subTest(args=args):
                change = price_command(book, args)
                self.assertEqual(change.key, "")
                self.assertIn("Price", change.reply + " " + change.reply)
        for args in (["show", "nobody"], ["remove", "nobody"],
                     ["set", "team", "billing=plan", "bots=A"],
                     ["set", "team", "billing=plan", "bots=A", "fee_usd_month=x"],
                     ["set", "team", "billing=wat", "bots=A"], ["set", "team"]):
            with self.subTest(args=args):
                change = account_command(book, args)
                self.assertEqual(change.key, "")
                self.assertTrue(change.reply)

    def test_plan_fee_carries_over_when_account_set_omits_it(self):
        from swarmly.telegram.prices import account_command, load_defaults
        change = account_command(load_defaults(),
                                 ["set", "claude-max", "bots=Claudebot"])
        self.assertEqual(change.key, "accounts/claude-max")
        self.assertEqual(change.value["fee_usd_month"], 200.0)
        self.assertEqual(change.value["source"], "https://claude.com/pricing")

    def test_duplicate_default_price_rows_are_refused(self):
        from swarmly.telegram.prices import PriceBookError, load_defaults
        text = ("accounts:\n  team:\n    billing: metered\n    bots: [A]\n"
                "    source: https://example.com/prices\n    as_of: 2026-12-08\n"
                "prices:\n  - {id: x/m, adapter: x, model: m, valid_from: 2026-12-01, "
                "usd_per_mtok: {in: 1.0, out: 2.0}, "
                "source: https://example.com/prices, as_of: 2026-12-08}\n"
                "  - {id: x/m, adapter: x, model: m, valid_from: 2026-12-01, "
                "usd_per_mtok: {in: 3.0, out: 4.0}, "
                "source: https://example.com/prices, as_of: 2026-12-08}\n")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prices.yaml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(PriceBookError) as caught:
                load_defaults(path)
        self.assertIn("duplicate", str(caught.exception))

    def test_overlapping_bots_are_refused_in_defaults_and_account_set(self):
        from swarmly.telegram.prices import PriceBookError, account_command, load_defaults
        text = ("accounts:\n"
                "  one:\n    billing: metered\n    bots: [Bot]\n"
                "    source: https://example.com/prices\n    as_of: 2026-12-08\n"
                "  two:\n    billing: metered\n    bots: [bot]\n"
                "    source: https://example.com/prices\n    as_of: 2026-12-08\n"
                "prices: []\n")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prices.yaml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(PriceBookError) as caught:
                load_defaults(path)
            self.assertIn("already in account", str(caught.exception))
        changed = account_command(load_defaults(),
                                  ["set", "team", "billing=metered", "bots=claudebot"])
        self.assertEqual(changed.key, "")
        self.assertIn("already in account", changed.reply)

    def test_an_existing_plan_can_switch_to_metered(self):
        from swarmly.telegram.prices import account_command, effective_book
        store = FakeStore({"accounts/team": {
            "id": "team", "billing": "plan", "fee_usd_month": 50.0,
            "bots": ["A", "B"], "source": "https://example.com/x",
            "as_of": "2026-12-08"}})
        change = account_command(effective_book(store), ["set", "team", "billing=metered"])
        self.assertEqual(change.key, "accounts/team")
        self.assertEqual(change.value["billing"], "metered")
        self.assertNotIn("fee_usd_month", change.value)
        self.assertEqual(change.value["bots"], ["A", "B"])


class StoreOverlayTests(unittest.TestCase):
    def test_store_rows_override_defaults_and_tombstones_hide_them(self):
        from swarmly.telegram.prices import effective_book
        store = FakeStore({
            "accounts/claude-max": {
                "id": "claude-max", "billing": "plan", "fee_usd_month": 250.0,
                "bots": ["Claudebot"], "source": "https://example.com/plan",
                "as_of": "2026-12-10"},
            "accounts/chatgpt-pro": {"removed": True},
            "accounts/team": {
                "id": "team", "billing": "metered", "bots": ["Alice", "Bob"],
                "source": "https://example.com/metered", "as_of": "2026-12-10"},
            "prices/dsh/deepseek-flash@2026-12-14": {"removed": True},
            "prices/test/gpt-4@2026-12-05": {
                "id": "test/gpt-4", "adapter": "test", "model": "gpt-4",
                "valid_from": "2026-12-05", "usd_per_mtok": {"in": 1.0, "out": 2.0},
                "source": "https://example.com/x", "as_of": "2026-12-10"},
            "prices/bad/row@2026-12-05": {"id": "bad/row", "adapter": "x",
                                          "model": "y", "valid_from": "not-a-date"},
        })
        book = effective_book(store)
        self.assertEqual(book.account_for("Claudebot").fee_usd_month, 250.0)
        self.assertIsNone(book.account_for("Codex"))
        self.assertEqual(book.account_for("Alice").id, "team")
        self.assertIsNone(book.price_for("dsh", "deepseek-flash", at(2026, 12, 14)))
        self.assertIsNotNone(book.price_for("dsh", "deepseek-v4-pro", at(2026, 12, 14)))
        found = book.price_for("test", "gpt-4", at(2026, 12, 7))
        self.assertEqual((found.id, found.usd_per_mtok), ("test/gpt-4", {"in": 1.0, "out": 2.0}))


class CommandTests(unittest.TestCase):
    def channel(self, store=None):
        channel = make_channel(make_config(state={"backend": "telegram"}))
        if store is not None:
            channel.state_link.store = store
        return channel

    def say(self, channel, text, **kw):
        run(channel.handle_event(event(text, author_id=ADMIN_ID, username="alice",
                                       is_bot=False, **kw)))
        return channel._test_sender.last

    def test_price_lists_the_default_book_with_sources(self):
        channel = self.channel()
        reply = self.say(channel, "/price@HermesBot")
        self.assertIn("Price book:", reply)
        self.assertIn("dsh/deepseek-flash@2026-12-14", reply)
        self.assertIn("api-docs.deepseek.com", reply)
        self.assertTrue(is_command_reply(reply))
        self.assertIn("Price row dsh/deepseek-flash@2026-12-14:",
                      self.say(channel, "/price@HermesBot show dsh/deepseek-flash"))

    def test_price_set_writes_a_validated_row_and_remove_hides_a_default(self):
        from swarmly.telegram.prices import effective_book
        store = FakeStore()
        channel = self.channel(store)
        windows = ('[{"name":"night","hours":["22:00-02:00"],"multiplier":0.5},'
                   '{"name":"base","default":true,"multiplier":1.0}]')
        reply = self.say(channel, "/price@HermesBot set test/row adapter=test model=gpt-* "
                                   "valid_from=2026-12-01 in=1.5 cache_read=0.15 out=3 "
                                   f"windows={windows} source=https://example.com/x "
                                   "as_of=2026-12-08")
        self.assertEqual(reply, "Price row test/row@2026-12-01 saved.")
        self.assertIn("prices/test/row@2026-12-01", store.data)
        book = effective_book(store)
        row = book.price_for("test", "gpt-4-mini", at(2026, 12, 7))
        self.assertEqual((row.id, row.usd_per_mtok),
                         ("test/row", {"in": 1.5, "cache_read": 0.15, "out": 3.0}))
        removed = self.say(channel, "/price@HermesBot remove dsh/deepseek-flash@2026-12-14")
        self.assertEqual(removed, "Price row dsh/deepseek-flash@2026-12-14 removed.")
        self.assertIsNone(effective_book(store).price_for("dsh", "deepseek-flash",
                                                          at(2026, 12, 14)))

    def test_price_set_refuses_a_bad_row_without_writing(self):
        store = FakeStore()
        channel = self.channel(store)
        reply = self.say(channel, "/price@HermesBot set bad adapter=dsh model=x "
                                   "valid_from=2026-12-01 in=-1 out=2")
        self.assertIn("Price:", reply)
        self.assertIn("in", reply)
        self.assertEqual(store.data, {})
        self.assertIn("Usage: /price", self.say(channel, "/price@HermesBot nonsense"))

    def test_account_list_set_and_remove(self):
        from swarmly.telegram.prices import effective_book
        store = FakeStore()
        channel = self.channel(store)
        listing = self.say(channel, "/account@HermesBot")
        self.assertIn("Accounts (4):", listing)
        self.assertIn("Account deepseek-api: metered", listing)
        self.assertIn("Reasonix,DeepSeek", listing)
        reply = self.say(channel, "/account@HermesBot set team-plan billing=plan "
                                   "bots=Alice,Bob fee_usd_month=50 "
                                   "source=https://example.com/plan as_of=2026-12-08")
        self.assertEqual(reply, "Account team-plan saved.")
        self.assertIn("accounts/team-plan", store.data)
        self.assertEqual(effective_book(store).account_for("Bob").fee_usd_month, 50.0)
        refused = self.say(channel, "/account@HermesBot set bad-plan billing=plan bots=A")
        self.assertIn("Account:", refused)
        removed = self.say(channel, "/account@HermesBot remove claude-max")
        self.assertEqual(removed, "Account claude-max removed.")
        self.assertIsNone(effective_book(store).account_for("Claudebot"))

    def test_commands_are_admin_only_and_replies_count_as_machine_traffic(self):
        channel = self.channel()
        refusal = run(channel._handle_price_book(event(
            "/price@HermesBot", author_id=999, username="bob", is_bot=False)))
        self.assertIn("only the admin", refusal)
        self.assertTrue(is_command_reply(refusal))
        self.assertEqual(run(channel._handle_price_book(event(
            "/price@HermesBot", author_id=999, username="peer", is_bot=True))), "")
        self.assertTrue(is_command_reply("Price book: 4 accounts, 4 price rows."))
        self.assertTrue(is_command_reply("Account team-plan saved."))
        self.assertTrue(is_command_reply("Usage: /account | /account show <id>"))
        self.assertFalse(is_command_reply("Price book: I updated the DeepSeek rate"))

    def test_a_write_needs_a_ready_store(self):
        channel = self.channel()
        reply = self.say(channel, "/account@HermesBot set team-plan billing=metered bots=A")
        self.assertIn("price book changes require the state store", reply)
        self.assertFalse(is_command_reply("not a command reply"))


if __name__ == "__main__":
    unittest.main()
