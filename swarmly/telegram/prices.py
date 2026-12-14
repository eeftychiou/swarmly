"""The price book: accounts, price rows with history and windows, and their commands (§7.3).

Prices change (DeepSeek, for example, publishes peak and off-peak rates by UTC hour and
changes them without notice), so the book is data, not code: shipped defaults live in
``prices.yaml`` beside this module (each citing its source page and ``as_of`` date), and the
admin edits or supersedes them in the shared state store at ``accounts/<id>`` and
``prices/<id>@<valid_from>``. A store record wins over the shipped default with the same key;
a record ``{"removed": true}`` hides a default without deleting the shipped file.

Matching a turn uses the account assigned to the bot, the price row for its adapter and
model (exact match first, then the longest glob, latest ``valid_from`` not after the turn),
and the UTC time-of-day window of that row. ``cost_est_usd`` computation is slice 6.5; this
module provides the matching facts it prices from.
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from swarmly.state import keys as K

logger = logging.getLogger("swarmly.telegram")

#: The shipped defaults, read by every bot without a store write.
DEFAULT_PATH = Path(__file__).with_name("prices.yaml")

#: Billing modes (§7.1) and the kinds a price row can carry (§7.2/§7.3).
BILLINGS = ("metered", "plan")
RATE_KINDS = ("in", "cache_read", "cache_write", "out")

_DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DAY_INDEX = {
    "mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HOUR_RANGE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-(([01]\d|2[0-3]):([0-5]\d)|24:00)$")
_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_PRICE_ID = re.compile(r"^[A-Za-z0-9_./-]+$")


class PriceBookError(ValueError):
    """A price or account record that cannot be accepted."""


def _as_date(value: Any, field_name: str) -> str:
    """A YYYY-MM-DD date string (YAML may hand us a ``date`` already)."""
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return datetime.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise PriceBookError(f"{field_name}: expected YYYY-MM-DD, got {value!r}")


def _check_source(value: Any, field_name: str = "source") -> str:
    if value in (None, ""):
        return ""
    text = str(value).strip()
    if not text.startswith(("http://", "https://")):
        raise PriceBookError(f"{field_name}: expected a URL, got {value!r}")
    return text


def _rate(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PriceBookError(f"{field_name}: expected a non-negative number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise PriceBookError(f"{field_name}: expected a non-negative number, got {value!r}")
    return number


def _day_numbers(value: Any) -> Tuple[int, ...]:
    if value in (None, ""):
        return ()
    items: Sequence[Any]
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise PriceBookError(f"window days: expected Mon-Fri or a list, got {value!r}")
    found = set()
    for item in items:
        text = str(item).strip()
        if "-" in text:
            left, right = text.split("-", 1)
            start, end = _day_number(left), _day_number(right)
            days = (range(start, end + 1) if start <= end
                    else list(range(start, 7)) + list(range(0, end + 1)))
            found.update(days)
        else:
            found.add(_day_number(text))
    return tuple(sorted(found))


def _day_number(text: str) -> int:
    day = _DAY_INDEX.get(str(text).strip().lower())
    if day is None:
        raise PriceBookError(f"window days: unknown day {text!r}")
    return day


def _hour_ranges(value: Any) -> Tuple[Tuple[int, int], ...]:
    if value in (None, ""):
        return ()
    items: Sequence[Any]
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise PriceBookError(f"window hours: expected a list of HH:MM-HH:MM, got {value!r}")
    found: List[Tuple[int, int]] = []
    for item in items:
        found_range = _hour_range(str(item).strip())
        if found_range:
            found.append(found_range)
    return tuple(found)


def _clock_text(minutes: int) -> str:
    if minutes >= 1440:
        return "24:00"
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _hour_range(text: str) -> Optional[Tuple[int, int]]:
    match = _HOUR_RANGE.fullmatch(text)
    if not match:
        raise PriceBookError(f"window hours: expected HH:MM-HH:MM, got {text!r}")
    start = int(match.group(1)) * 60 + int(match.group(2))
    end = 1440 if match.group(3) == "24:00" else int(match.group(4)) * 60 + int(match.group(5))
    if end == start:
        raise PriceBookError(f"window hours: empty range {text!r}")
    return start, end


@dataclass(frozen=True)
class Window:
    """One time-of-day window of a price row: days/hours are UTC; empty means any."""

    name: str
    multiplier: float
    days: Tuple[int, ...] = ()
    hours: Tuple[Tuple[int, int], ...] = ()
    default: bool = False

    @classmethod
    def from_dict(cls, data: Any) -> "Window":
        if not isinstance(data, dict):
            raise PriceBookError(f"window: expected an object, got {type(data).__name__}")
        unknown = set(data) - {"name", "multiplier", "days", "hours", "default"}
        if unknown:
            raise PriceBookError(f"window: unknown field(s) {', '.join(sorted(unknown))}")
        name = str(data.get("name") or "").strip()
        if not name:
            raise PriceBookError("window: needs a name")
        if "multiplier" not in data:
            raise PriceBookError(f"window {name}: needs a multiplier")
        multiplier = _rate(data["multiplier"], f"window {name} multiplier")
        is_default = data.get("default", False)
        if not isinstance(is_default, bool):
            raise PriceBookError(f"window {name}: default must be true or false")
        return cls(name=name, multiplier=multiplier, days=_day_numbers(data.get("days")),
                   hours=_hour_ranges(data.get("hours")), default=is_default)

    def matches(self, moment: datetime.datetime) -> bool:
        # A wrapping range (e.g. 22:00-02:00) is checked against the moment's UTC weekday:
        # the day it started is not consulted (a Monday night into Tuesday matches Monday
        # only for 22:00-23:59 and any weekday for 00:00-02:00).
        if self.days and moment.weekday() not in self.days:
            return False
        if not self.hours:
            return True
        minute = moment.hour * 60 + moment.minute
        for start, end in self.hours:
            if start < end and start <= minute < end:
                return True
            if start > end and (minute >= start or minute < end):
                return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": self.name, "multiplier": self.multiplier}
        if self.days:
            out["days"] = [_DAY_NAMES[day] for day in self.days]
        if self.hours:
            out["hours"] = [f"{_clock_text(start)}-{_clock_text(end)}"
                            for start, end in self.hours]
        if self.default:
            out["default"] = True
        return out


@dataclass(frozen=True)
class Account:
    """Who pays, and how (§7.3): a metered account or a plan with a monthly fee."""

    id: str
    billing: str
    bots: Tuple[str, ...] = ()
    fee_usd_month: Optional[float] = None
    source: str = ""
    as_of: str = ""

    @classmethod
    def from_dict(cls, data: Any, *, id: Optional[str] = None) -> "Account":
        if not isinstance(data, dict):
            raise PriceBookError(f"account: expected an object, got {type(data).__name__}")
        unknown = set(data) - {"id", "billing", "fee_usd_month", "bots", "source", "as_of"}
        if unknown:
            raise PriceBookError(f"account: unknown field(s) {', '.join(sorted(unknown))}")
        wanted = str(id if id is not None else data.get("id") or "").strip()
        if not wanted or not _ACCOUNT_ID.fullmatch(wanted):
            raise PriceBookError(f"account id {wanted!r}: use letters, digits, ._-")
        if id is not None and data.get("id") not in (None, "", wanted):
            raise PriceBookError(f"account {wanted}: id in record does not match its key")
        billing = str(data.get("billing") or "").strip().lower()
        if billing not in BILLINGS:
            raise PriceBookError(f"account {wanted}: billing must be one of {', '.join(BILLINGS)}")
        raw_bots = data.get("bots")
        if isinstance(raw_bots, str):
            raw_bots = [part.strip() for part in raw_bots.split(",") if part.strip()]
        if not isinstance(raw_bots, (list, tuple)) or not raw_bots:
            raise PriceBookError(f"account {wanted}: needs a non-empty bots list")
        bots = tuple(str(bot).strip() for bot in raw_bots if str(bot).strip())
        if not bots:
            raise PriceBookError(f"account {wanted}: needs a non-empty bots list")
        fee_raw = data.get("fee_usd_month")
        if billing == "plan":
            if fee_raw is None:
                raise PriceBookError(f"account {wanted}: a plan account needs fee_usd_month")
            fee = _rate(fee_raw, f"account {wanted} fee_usd_month")
        else:
            if fee_raw is not None:
                raise PriceBookError(f"account {wanted}: a metered account has no fee_usd_month")
            fee = None
        as_of_raw = data.get("as_of")
        as_of = "" if as_of_raw in (None, "") else _as_date(as_of_raw, f"account {wanted} as_of")
        return cls(id=wanted, billing=billing, bots=bots, fee_usd_month=fee,
                   source=_check_source(data.get("source"), f"account {wanted} source"),
                   as_of=as_of)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id, "billing": self.billing,
                               "bots": list(self.bots)}
        if self.fee_usd_month is not None:
            out["fee_usd_month"] = self.fee_usd_month
        out["source"] = self.source
        out["as_of"] = self.as_of
        return out


@dataclass(frozen=True)
class PriceRow:
    """One price row: adapter + model (exact or glob), valid from a date, with windows."""

    id: str
    adapter: str
    model: str
    valid_from: str
    usd_per_mtok: Dict[str, float] = field(default_factory=dict)
    windows: Tuple[Window, ...] = ()
    source: str = ""
    as_of: str = ""

    @property
    def key(self) -> str:
        return f"{self.id}@{self.valid_from}"

    @classmethod
    def from_dict(cls, data: Any, *, id: Optional[str] = None,
                  valid_from: Optional[str] = None) -> "PriceRow":
        if not isinstance(data, dict):
            raise PriceBookError(f"price row: expected an object, got {type(data).__name__}")
        unknown = set(data) - {"id", "adapter", "model", "valid_from", "usd_per_mtok",
                               "windows", "source", "as_of"}
        if unknown:
            raise PriceBookError(f"price row: unknown field(s) {', '.join(sorted(unknown))}")
        wanted = str(id if id is not None else data.get("id") or "").strip()
        if not wanted or not _PRICE_ID.fullmatch(wanted):
            raise PriceBookError(f"price id {wanted!r}: use letters, digits, ._/-")
        if id is not None and data.get("id") not in (None, "", wanted):
            raise PriceBookError(f"price row {wanted}: id in record does not match its key")
        raw_from = data.get("valid_from")
        if valid_from is not None:
            date = _as_date(valid_from, f"price row {wanted} valid_from")
            if raw_from not in (None, "") \
                    and _as_date(raw_from, f"price row {wanted} valid_from") != date:
                raise PriceBookError(f"price row {wanted}: valid_from does not match its key")
        else:
            date = _as_date(raw_from, f"price row {wanted} valid_from")
        adapter = str(data.get("adapter") or "").strip().lower()
        if not adapter or any(ch.isspace() for ch in adapter):
            raise PriceBookError(f"price row {wanted}: needs an adapter name")
        model = str(data.get("model") or "").strip()
        if not model:
            raise PriceBookError(f"price row {wanted}: needs a model name or glob")
        raw_rates = data.get("usd_per_mtok")
        if not isinstance(raw_rates, dict) or not raw_rates:
            raise PriceBookError(f"price row {wanted}: usd_per_mtok needs rates (in, out, ...)")
        unknown_rates = set(raw_rates) - set(RATE_KINDS)
        if unknown_rates:
            raise PriceBookError(
                f"price row {wanted}: unknown rate kind(s) {', '.join(sorted(unknown_rates))}")
        rates = {kind: _rate(raw_rates[kind], f"price row {wanted} usd_per_mtok.{kind}")
                 for kind in RATE_KINDS if kind in raw_rates}
        raw_windows = data.get("windows") or []
        if not isinstance(raw_windows, (list, tuple)):
            raise PriceBookError(f"price row {wanted}: windows must be a list")
        windows = tuple(item if isinstance(item, Window) else Window.from_dict(item)
                        for item in raw_windows)
        if len([window for window in windows if window.default]) > 1:
            raise PriceBookError(f"price row {wanted}: at most one default window")
        as_of_raw = data.get("as_of")
        as_of = "" if as_of_raw in (None, "") else _as_date(as_of_raw,
                                                            f"price row {wanted} as_of")
        return cls(id=wanted, adapter=adapter, model=model, valid_from=date,
                   usd_per_mtok=rates, windows=windows,
                   source=_check_source(data.get("source"), f"price row {wanted} source"),
                   as_of=as_of)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "id": self.id, "adapter": self.adapter, "model": self.model,
            "valid_from": self.valid_from,
            "usd_per_mtok": {kind: self.usd_per_mtok[kind]
                             for kind in RATE_KINDS if kind in self.usd_per_mtok},
            "source": self.source, "as_of": self.as_of,
        }
        if self.windows:
            out["windows"] = [window.to_dict() for window in self.windows]
        return out


def _utc_datetime(at: Any) -> datetime.datetime:
    if isinstance(at, datetime.datetime):
        return (at.astimezone(datetime.timezone.utc) if at.tzinfo is not None
                else at.replace(tzinfo=datetime.timezone.utc))
    if isinstance(at, datetime.date):
        return datetime.datetime(at.year, at.month, at.day,
                                 tzinfo=datetime.timezone.utc)
    if isinstance(at, str):
        try:
            text = at[:-1] + "+00:00" if at.endswith("Z") else at
            found = datetime.datetime.fromisoformat(text)
            return (found.astimezone(datetime.timezone.utc) if found.tzinfo is not None
                    else found.replace(tzinfo=datetime.timezone.utc))
        except ValueError:
            return datetime.datetime.combine(datetime.date.fromisoformat(at),
                                             datetime.time(),
                                             tzinfo=datetime.timezone.utc)
    return datetime.datetime.fromtimestamp(float(at), datetime.timezone.utc)


def window_for(row: PriceRow, at: Any) -> Window:
    """The window of *row* in force at *at*: first explicit match, else its default."""
    moment = _utc_datetime(at)
    for window in row.windows:
        if not window.default and window.matches(moment):
            return window
    for window in row.windows:
        if window.default:
            return window
    return Window(name="", multiplier=1.0)


@dataclass(frozen=True)
class PriceBook:
    """The effective book: shipped defaults overlaid with store records."""

    accounts: Tuple[Account, ...] = ()
    prices: Tuple[PriceRow, ...] = ()

    def account_for(self, bot: str) -> Optional[Account]:
        wanted = str(bot or "").strip().lower()
        if not wanted:
            return None
        for account in self.accounts:
            if any(str(name).strip().lower() == wanted for name in account.bots):
                return account
        return None

    def price_for(self, adapter: str, model: str, at: Any) -> Optional[PriceRow]:
        wanted_adapter = str(adapter or "").strip().lower()
        wanted_model = str(model or "").strip()
        if not wanted_adapter or not wanted_model:
            return None
        day = _utc_datetime(at).date().isoformat()
        eligible = [row for row in self.prices
                    if row.adapter == wanted_adapter and row.valid_from <= day]
        exact = [row for row in eligible if row.model == wanted_model]
        if exact:
            return max(exact, key=lambda row: (row.valid_from, row.id))
        globs = [row for row in eligible
                 if any(ch in row.model for ch in "*?[")
                 and fnmatch.fnmatchcase(wanted_model, row.model)]
        if globs:
            return max(globs, key=lambda row: (len(row.model), row.valid_from, row.id))
        return None


def _check_bot_overlap(accounts: Sequence[Account]) -> Optional[str]:
    """The first bot assigned to two accounts (or None): matching must be unambiguous."""
    seen: Dict[str, str] = {}
    for account in accounts:
        for bot in account.bots:
            key = bot.strip().lower()
            if key in seen and seen[key] != account.id:
                return f"bot {bot} is already in account {seen[key]}"
            seen[key] = account.id
    return None


def load_defaults(path: Optional[Path] = None) -> PriceBook:
    """Load the shipped defaults; every row must cite a source and as_of (§7.3)."""
    import yaml
    book_path = Path(path) if path is not None else DEFAULT_PATH
    try:
        data = yaml.safe_load(book_path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise PriceBookError(f"cannot read price book {book_path}: {exc}") from None
    except Exception as exc:                          # noqa: BLE001 - bad YAML
        raise PriceBookError(f"invalid price book YAML in {book_path}: {exc}") from None
    if not isinstance(data, dict):
        raise PriceBookError("price book: expected a mapping with accounts and prices")
    raw_accounts = data.get("accounts") or {}
    raw_prices = data.get("prices") or []
    if not isinstance(raw_accounts, dict):
        raise PriceBookError("price book: accounts must be a mapping")
    if not isinstance(raw_prices, list):
        raise PriceBookError("price book: prices must be a list")
    accounts = []
    for account_id, spec in raw_accounts.items():
        account = Account.from_dict(spec, id=str(account_id))
        if not account.source:
            raise PriceBookError(f"default account {account.id}: missing source")
        if not account.as_of:
            raise PriceBookError(f"default account {account.id}: missing as_of")
        accounts.append(account)
    overlap = _check_bot_overlap(accounts)
    if overlap:
        raise PriceBookError(overlap)
    prices = []
    seen = set()
    for spec in raw_prices:
        row = PriceRow.from_dict(spec)
        if row.key in seen:
            raise PriceBookError(f"price book: duplicate price row {row.key}")
        seen.add(row.key)
        if not row.source:
            raise PriceBookError(f"default price row {row.key}: missing source")
        if not row.as_of:
            raise PriceBookError(f"default price row {row.key}: missing as_of")
        prices.append(row)
    return PriceBook(tuple(sorted(accounts, key=lambda account: account.id)),
                     tuple(sorted(prices, key=lambda row: (row.id, row.valid_from))))


def effective_book(store: Any = None, *, defaults: Optional[PriceBook] = None) -> PriceBook:
    """The shipped defaults overlaid with the shared store's account and price records.

    A store record with the same key wins over its default; ``{"removed": true}`` hides a
    default; a malformed record is logged and skipped so one bad write cannot break the book.
    """
    base = defaults if defaults is not None else load_defaults()
    accounts = {account.id: account for account in base.accounts}
    prices = {(row.id, row.valid_from): row for row in base.prices}
    ready = store is not None and getattr(store, "ready", False)
    if ready:
        try:
            account_keys = list(store.keys("accounts/"))
        except Exception:                              # noqa: BLE001 - a read never breaks the book
            account_keys = []
        for key in account_keys:
            account_id = K.account_of(key)
            data = store.read(key)
            if not account_id or not isinstance(data, dict):
                continue
            if data.get("removed") is True:
                accounts.pop(account_id, None)
                continue
            try:
                accounts[account_id] = Account.from_dict(data, id=account_id)
            except PriceBookError as exc:
                logger.warning("price book: ignored store account %s: %s", key, exc)
        try:
            price_keys = list(store.keys("prices/"))
        except Exception:                              # noqa: BLE001 - a read never breaks the book
            price_keys = []
        for key in price_keys:
            found = K.price_of(key)
            data = store.read(key)
            if not found or not isinstance(data, dict):
                continue
            if data.get("removed") is True:
                prices.pop(found, None)
                continue
            try:
                prices[found] = PriceRow.from_dict(data, id=found[0], valid_from=found[1])
            except PriceBookError as exc:
                logger.warning("price book: ignored store price %s: %s", key, exc)
    return PriceBook(tuple(accounts[key] for key in sorted(accounts)),
                     tuple(prices[key] for key in sorted(prices)))


# -- the /price and /account commands ---------------------------------------------------

PRICE_USAGE = (
    "Usage: /price | /price show <id>[@<date>] | /price set <id> adapter=<type> "
    "model=<name|glob> valid_from=YYYY-MM-DD in=<usd/Mtok> [cache_read=...] "
    "[cache_write=...] out=<usd/Mtok> [windows=<json>] [source=<url>] "
    "[as_of=YYYY-MM-DD] | /price remove <id>@<date>")
ACCOUNT_USAGE = (
    "Usage: /account | /account show <id> | /account set <id> billing=<plan|metered> "
    "bots=<A,B> [fee_usd_month=<usd>] [source=<url>] [as_of=YYYY-MM-DD] | "
    "/account remove <id>")
MAX_LISTED = 20


@dataclass(frozen=True)
class Change:
    """A command's answer, plus the store write it asks the channel to make (when any)."""

    reply: str
    key: str = ""
    value: Optional[Dict[str, Any]] = None


def _options(args: Sequence[str]) -> Tuple[List[str], Dict[str, str]]:
    positional: List[str] = []
    options: Dict[str, str] = {}
    for token in args:
        if "=" in token:
            name, value = token.split("=", 1)
            options[name.strip().lower()] = value.strip()
        elif token.strip():
            positional.append(token.strip())
    return positional, options


def _number_option(value: Any, field_name: str) -> float:
    try:
        return _rate(float(value), field_name)
    except (TypeError, ValueError):
        raise PriceBookError(
            f"{field_name}: expected a non-negative number, got {value!r}") from None


def _rates_from_options(options: Dict[str, str], row_id: str) -> Dict[str, float]:
    rates = {}
    for kind in RATE_KINDS:
        if kind in options:
            rates[kind] = _number_option(options[kind],
                                         f"price row {row_id} usd_per_mtok.{kind}")
    if not rates:
        raise PriceBookError(f"price row {row_id}: needs at least one of {', '.join(RATE_KINDS)}")
    return rates


def _price_from_args(args: Sequence[str]) -> PriceRow:
    positional, options = _options(args)
    if len(positional) != 1:
        raise PriceBookError("expected one price id")
    row_id = positional[0]
    allowed = {"adapter", "model", "valid_from", "windows", "source", "as_of", *RATE_KINDS}
    unknown = set(options) - allowed
    if unknown:
        raise PriceBookError(f"unknown option(s): {', '.join(sorted(unknown))}")
    adapter = options.get("adapter", "")
    model = options.get("model", "")
    if "/" in row_id:
        derived_adapter, derived_model = row_id.split("/", 1)
        adapter = adapter or derived_adapter
        model = model or derived_model
    if not adapter:
        raise PriceBookError("needs adapter=<type> (or an id like <adapter>/<model>)")
    if not model:
        raise PriceBookError("needs model=<name|glob> (or an id like <adapter>/<model>)")
    if "valid_from" not in options:
        raise PriceBookError("needs valid_from=YYYY-MM-DD")
    rates = _rates_from_options(options, row_id)
    windows: Any = []
    if "windows" in options:
        try:
            windows = json.loads(options["windows"])
        except ValueError as exc:
            raise PriceBookError(f"windows: invalid JSON ({exc})") from None
        if not isinstance(windows, list):
            raise PriceBookError("windows: expected a JSON list")
    data: Dict[str, Any] = {
        "id": row_id, "adapter": adapter, "model": model,
        "valid_from": options["valid_from"], "usd_per_mtok": rates,
        "windows": windows, "source": options.get("source", ""),
        "as_of": options.get("as_of", ""),
    }
    return PriceRow.from_dict(data)


def _split_ref(text: str) -> Tuple[str, str]:
    if "@" not in text:
        raise PriceBookError(f"expected <id>@<YYYY-MM-DD>, got {text!r}")
    row_id, date = text.rsplit("@", 1)
    return row_id, _as_date(date, "valid_from")


def _num(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:g}"


def _window_text(window: Window) -> str:
    parts = [f"{window.name} x{window.multiplier:g}"]
    if window.days:
        parts.append("days=" + ",".join(_DAY_NAMES[day] for day in window.days))
    if window.hours:
        parts.append("hours=" + ",".join(
            f"{_clock_text(start)}-{_clock_text(end)}" for start, end in window.hours))
    if window.default:
        parts.append("default")
    return " ".join(parts)


def describe_price(row: PriceRow) -> str:
    rates = ", ".join(f"{kind} {_num(row.usd_per_mtok.get(kind))}" for kind in RATE_KINDS
                      if kind in row.usd_per_mtok)
    lines = [
        f"Price row {row.key}:",
        f"  adapter {row.adapter}, model {row.model}, valid from {row.valid_from}",
        f"  usd_per_mtok: {rates}",
    ]
    if row.windows:
        lines.append("  windows: " + "; ".join(_window_text(window) for window in row.windows))
    lines.append(f"  source: {row.source or 'not cited'}"
                 + (f" as of {row.as_of}" if row.as_of else ""))
    return "\n".join(lines)


def describe_book(book: PriceBook) -> str:
    lines = [f"Price book: {len(book.accounts)} accounts, {len(book.prices)} price rows.",
             "Accounts:"]
    for account in book.accounts[:MAX_LISTED]:
        fee = f" ${account.fee_usd_month:.2f}/mo" if account.fee_usd_month is not None else ""
        lines.append(f"  {account.id} {account.billing}{fee} bots={','.join(account.bots)}")
    if len(book.accounts) > MAX_LISTED:
        lines.append(f"  … and {len(book.accounts) - MAX_LISTED} more")
    lines.append("Prices:")
    for row in book.prices[:MAX_LISTED]:
        rates = " ".join(f"{kind}={_num(row.usd_per_mtok[kind])}"
                         for kind in RATE_KINDS if kind in row.usd_per_mtok)
        windows = (" windows=" + ";".join(f"{w.name}x{w.multiplier:g}" for w in row.windows)
                   if row.windows else "")
        source = f" ({row.source} as of {row.as_of})" if row.source else ""
        lines.append(f"  {row.key} {row.adapter}/{row.model}: {rates}{windows}{source}")
    if len(book.prices) > MAX_LISTED:
        lines.append(f"  … and {len(book.prices) - MAX_LISTED} more")
    return "\n".join(lines)


def describe_account(account: Account) -> str:
    fee = (f" fee=${account.fee_usd_month:.2f}/mo"
           if account.fee_usd_month is not None else "")
    source = (f" source={account.source}" if account.source else "")
    return (f"Account {account.id}: {account.billing}{fee} "
            f"bots={','.join(account.bots)}{source}"
            + (f" as of {account.as_of}" if account.as_of else ""))


def describe_accounts(book: PriceBook) -> str:
    lines = [f"Accounts ({len(book.accounts)}):"]
    for account in book.accounts[:MAX_LISTED]:
        lines.append("  " + describe_account(account))
    if len(book.accounts) > MAX_LISTED:
        lines.append(f"  … and {len(book.accounts) - MAX_LISTED} more")
    return "\n".join(lines)


def price_command(book: PriceBook, args: Sequence[str]) -> Change:
    """``/price``: list/show rows, or set/remove one (the channel performs the write)."""
    args = list(args)
    if not args or args[0].lower() == "list":
        return Change(describe_book(book))
    action = args[0].lower()
    if action == "show":
        if len(args) != 2:
            return Change(PRICE_USAGE)
        if "@" in args[1]:
            try:
                row_id, date = _split_ref(args[1])
            except PriceBookError as exc:
                return Change(f"Price: {exc}")
        else:
            row_id, date = args[1], ""
        rows = [row for row in book.prices if row.id == row_id
                and (not date or row.valid_from == date)]
        if not rows:
            return Change(f"Price row {args[1]}: not found.")
        return Change("\n".join(describe_price(row) for row in rows))
    if action == "set":
        try:
            row = _price_from_args(args[1:])
        except PriceBookError as exc:
            return Change(f"Price: {exc}\n{PRICE_USAGE}")
        return Change(f"Price row {row.key} saved.", K.price(row.id, row.valid_from),
                      row.to_dict())
    if action == "remove":
        if len(args) == 2:
            try:
                row_id, date = _split_ref(args[1])
            except PriceBookError as exc:
                return Change(f"Price: {exc}")
        elif len(args) == 3:
            try:
                row_id, date = args[1], _as_date(args[2], "valid_from")
            except PriceBookError as exc:
                return Change(f"Price: {exc}")
        else:
            return Change(PRICE_USAGE)
        if not any(row.id == row_id and row.valid_from == date for row in book.prices):
            return Change(f"Price row {row_id}@{date}: no such price row.")
        return Change(f"Price row {row_id}@{date} removed.", K.price(row_id, date),
                      {"removed": True})
    return Change(PRICE_USAGE)


def _account_from_args(book: PriceBook, args: Sequence[str]) -> Account:
    positional, options = _options(args)
    if len(positional) != 1:
        raise PriceBookError("expected one account id")
    account_id = positional[0]
    allowed = {"billing", "bots", "fee_usd_month", "source", "as_of"}
    unknown = set(options) - allowed
    if unknown:
        raise PriceBookError(f"unknown option(s): {', '.join(sorted(unknown))}")
    existing = next((account for account in book.accounts if account.id == account_id), None)
    billing = options.get("billing")
    if billing is None:
        billing = existing.billing if existing is not None else ""
    data: Dict[str, Any] = {"id": account_id, "billing": billing}
    if "bots" in options:
        data["bots"] = [part.strip() for part in options["bots"].split(",") if part.strip()]
    elif existing is not None:
        data["bots"] = list(existing.bots)
    if "fee_usd_month" in options:
        data["fee_usd_month"] = _number_option(options["fee_usd_month"],
                                               f"account {account_id} fee_usd_month")
    elif billing == "plan" and existing is not None and existing.fee_usd_month is not None:
        data["fee_usd_month"] = existing.fee_usd_month
    if "source" in options:
        data["source"] = options["source"]
    elif existing is not None:
        data["source"] = existing.source
    if "as_of" in options:
        data["as_of"] = options["as_of"]
    elif existing is not None:
        data["as_of"] = existing.as_of
    return Account.from_dict(data, id=account_id)


def account_command(book: PriceBook, args: Sequence[str]) -> Change:
    """``/account``: list/show accounts, or set/remove one (the channel performs the write)."""
    args = list(args)
    if not args or args[0].lower() == "list":
        return Change(describe_accounts(book))
    action = args[0].lower()
    if action == "show":
        if len(args) != 2:
            return Change(ACCOUNT_USAGE)
        account = next((found for found in book.accounts if found.id == args[1]), None)
        if account is None:
            return Change(f"Account {args[1]}: not found.")
        return Change(describe_account(account))
    if action == "set":
        try:
            account = _account_from_args(book, args[1:])
        except PriceBookError as exc:
            return Change(f"Account: {exc}\n{ACCOUNT_USAGE}")
        overlap = _check_bot_overlap([*book.accounts, account])
        if overlap:
            return Change(f"Account: {overlap}")
        return Change(f"Account {account.id} saved.", K.account(account.id),
                      account.to_dict())
    if action == "remove":
        if len(args) != 2:
            return Change(ACCOUNT_USAGE)
        account_id = args[1]
        if not any(account.id == account_id for account in book.accounts):
            return Change(f"Account {account_id}: no such account.")
        return Change(f"Account {account_id} removed.", K.account(account_id),
                      {"removed": True})
    return Change(ACCOUNT_USAGE)
