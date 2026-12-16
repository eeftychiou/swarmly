"""Plan-fee allocation and plan use (dashboard v2 §7.1/§7.3, slice 6.7 / #702).

The desk derives a month's costs from the ledger rows and the price book; nothing is stored.
The three totals of §7.1 stay separate:

- **Spend** sums only ``spend`` rows on a metered account.
- **Plan fees** allocate each plan account's monthly fee to projects by each project's share
  of that account's tokens in the month (Q4, by tokens), recomputed as the month grows.
- **API-equivalent** is the metered value of a plan account's turns, never added to Spend.

A turn's value is its computed ``cost_est_usd``, falling back to its reported ``cost_usd``
when no price row estimated it. A row's tokens are ``tokens_in + tokens_out`` (unknown
sides count zero); the empty project key ``""`` is General and takes its token share like
any other bucket. The first month in the ledger history, and any month containing rows with
no ledger v2 fields, is marked *partial*: those rows cannot be allocated accurately. Quota
reported by a runtime is shown per plan account, per bot and as the account's newest report;
a plan with no report says ``None`` rather than guessing.
"""

from __future__ import annotations

import datetime
import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from swarmly.telegram import usage as usage_mod

#: Fields added by ledger v2 (§7.2). A row carrying none of them predates the fields and
#: makes its month partial; old rows have ``tokens_in``/``tokens_out``/``model`` only.
_V2_TEXT_FIELDS = ("project", "role", "adapter", "account", "turn_id", "price_id")
_V2_SPLIT_FIELDS = ("tokens_fresh_in", "tokens_cache_read", "tokens_cache_write",
                    "tokens_reasoning")
_MONTH = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def _value(row: Any, name: str, default: Any = None) -> Any:
    """One row field, whether the row is a :class:`usage.Entry` or a plain mapping."""
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _count(value: Any) -> Optional[int]:
    number = _number(value)
    return int(number) if number is not None and number >= 0 else None


def _money(value: Any) -> Optional[float]:
    number = _number(value)
    return round(number, 6) if number is not None and number >= 0 else None


def _alias(row: Any) -> str:
    return str(_value(row, "alias", "") or "").strip().lstrip("@")


def utc_month(moment: Any) -> str:
    """The UTC calendar month of an epoch timestamp, as ``YYYY-MM``."""
    number = _number(moment)
    if number is None:
        raise ValueError(f"moment must be epoch seconds, got {moment!r}")
    found = datetime.datetime.fromtimestamp(number, datetime.timezone.utc)
    return f"{found.year:04d}-{found.month:02d}"


def month_bounds(month: Any) -> Tuple[float, float]:
    """The UTC ``[start, end)`` epoch bounds of a ``YYYY-MM`` month or timestamp."""
    if isinstance(month, str):
        match = _MONTH.fullmatch(month)
        if match is None:
            raise ValueError(f"month must be YYYY-MM, got {month!r}")
        year, mon = int(match.group(1)), int(match.group(2))
    else:
        number = _number(month)
        if number is None:
            raise ValueError(f"month must be YYYY-MM or epoch seconds, got {month!r}")
        found = datetime.datetime.fromtimestamp(number, datetime.timezone.utc)
        year, mon = found.year, found.month
    start = datetime.datetime(year, mon, 1, tzinfo=datetime.timezone.utc)
    if mon == 12:
        end = datetime.datetime(year + 1, 1, 1, tzinfo=datetime.timezone.utc)
    else:
        end = datetime.datetime(year, mon + 1, 1, tzinfo=datetime.timezone.utc)
    return start.timestamp(), end.timestamp()


def row_tokens(row: Any) -> int:
    """All known tokens of one row: ``tokens_in + tokens_out`` (unknown sides count zero)."""
    total_in = _count(_value(row, "tokens_in"))
    if total_in is None:
        parts = [_count(_value(row, name)) for name in
                 ("tokens_fresh_in", "tokens_cache_read", "tokens_cache_write")]
        known = [part for part in parts if part is not None]
        total_in = sum(known) if known else 0
    total_out = _count(_value(row, "tokens_out"))
    return total_in + (total_out if total_out is not None else 0)


def row_cost_usd(row: Any) -> Optional[float]:
    """A turn's dollar value: its computed estimate, else its reported cost, else None."""
    estimate = _money(_value(row, "cost_est_usd"))
    if estimate is not None:
        return estimate
    return _money(_value(row, "cost_usd"))


def _is_v2_row(row: Any) -> bool:
    for name in _V2_TEXT_FIELDS:
        if str(_value(row, name, "") or "").strip():
            return True
    for name in _V2_SPLIT_FIELDS:
        if _value(row, name) is not None:
            return True
    if _value(row, "cost_kind") is not None:
        return True
    if _value(row, "cost_est_usd") is not None:
        return True
    return _value(row, "cost_est_approx") is True


def _account_id(row: Any, book: Any) -> str:
    direct = str(_value(row, "account", "") or "").strip()
    if direct:
        return direct
    # Since #717 a v2 row's empty account means "no account at turn time": never re-bill a
    # past turn through today's book. Only pre-v2 rows fall back to the bot's alias.
    if _is_v2_row(row):
        return ""
    alias = _alias(row)
    if not alias:
        return ""
    account = book.account_for(alias)
    return account.id if account is not None else ""


def _account_for_row(row: Any, book: Any) -> Any:
    wanted = _account_id(row, book)
    if not wanted:
        return None
    for account in book.accounts:
        if account.id == wanted:
            return account
    return None


def _cost_kind(row: Any) -> Optional[str]:
    value = _value(row, "cost_kind")
    if not isinstance(value, str):
        return None
    kind = value.strip().lower()
    return kind if kind in usage_mod.COST_KINDS else None


def plan_use(rows: Iterable[Any], book: Any) -> Dict[str, Optional[Dict[str, Any]]]:
    """Latest quota report per plan account, where its bots reported one (§7.1).

    Every bot's latest row carrying ``quota_left`` or ``quota_resets_at`` is kept in
    ``bots``; the account headline is the newest report across its bots. A plan with no
    report maps to ``None``; metered accounts and rows with no account are not part of
    plan use.
    """
    reports: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for row in rows or []:
        left = _number(_value(row, "quota_left"))
        resets = _number(_value(row, "quota_resets_at"))
        if left is None and resets is None:
            continue
        account = _account_for_row(row, book)
        if account is None:
            continue
        started = _number(_value(row, "started"))
        if started is None:
            continue
        alias = _alias(row)
        found = {"quota_left": left, "quota_resets_at": resets, "reported_at": started}
        bots = reports.setdefault(account.id, {})
        previous = bots.get(alias)
        if previous is None or started >= previous["reported_at"]:
            bots[alias] = found
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    for account in book.accounts:
        if account.billing != "plan":
            continue
        bots = reports.get(account.id) or {}
        if not bots:
            out[account.id] = None
            continue
        alias, latest = max(bots.items(),
                            key=lambda item: (item[1]["reported_at"], item[0]))
        out[account.id] = {
            "quota_left": latest["quota_left"],
            "quota_resets_at": latest["quota_resets_at"],
            "reported_at": latest["reported_at"],
            "bot": alias,
            "bots": {name: dict(report) for name, report in sorted(bots.items())},
        }
    return out


def _empty_account(account: Any = None) -> Dict[str, Any]:
    return {
        "billing": account.billing if account is not None else None,
        "fee_usd_month": account.fee_usd_month if account is not None else None,
        "tokens": 0,
        "tokens_by_project": {},
        "allocated_usd": 0.0,
        "unallocated_usd": 0.0,
        "allocated_by_project": {},
        "spend_usd": 0.0,
        "api_equivalent_usd": 0.0,
        "plan_use": None,
    }


def month_costs(rows: Iterable[Any], book: Any, month: Any) -> Dict[str, Any]:
    """One UTC month's costs: three totals, by project × bot, allocations and plan use.

    *rows* must be the full ledger history (not a rotated window): the first month is the
    earliest month present in it. *month* is ``YYYY-MM`` or any epoch timestamp inside it.
    Plan fees are allocated only when the account has tokens in the month (an idle plan's
    fee is reported as ``unallocated_usd``); a month before the ledger's earliest month
    reports no unallocated plan fees at all, since the ledger has no history for it (#724).
    Costs with no estimate or reported value are left out rather than counted as zero.
    ``partial`` is true for the first month of ledger history and for any month containing
    rows that carry no ledger v2 fields. Plan use is the latest quota report as of the
    month's end, so a past month never shows a later month's quota.
    """
    all_rows = list(rows or [])
    if isinstance(month, str):
        key = month
        month_bounds(month)
    else:
        key = utc_month(month)
    start, end = month_bounds(month)
    month_rows: List[Any] = []
    months = set()
    for row in all_rows:
        started = _number(_value(row, "started"))
        if started is None:
            continue
        months.add(utc_month(started))
        if start <= started < end:
            month_rows.append(row)
    first_month = min(months) if months else None
    before_history = first_month is not None and key < first_month
    partial = bool(month_rows) and (
        key == first_month or any(not _is_v2_row(row) for row in month_rows))

    totals = {"spend_usd": 0.0, "plan_fees_usd": 0.0, "unallocated_usd": 0.0,
              "api_equivalent_usd": 0.0}
    by_project: Dict[str, Dict[str, Any]] = {}
    accounts: Dict[str, Dict[str, Any]] = {}
    for account in getattr(book, "accounts", ()):
        accounts[account.id] = _empty_account(account)

    def project_bucket(project: str) -> Dict[str, Any]:
        if project not in by_project:
            by_project[project] = {
                "tokens": 0, "spend_usd": 0.0, "plan_fees_usd": 0.0,
                "api_equivalent_usd": 0.0, "bots": {},
            }
        return by_project[project]

    for row in month_rows:
        alias = _alias(row)
        project = str(_value(row, "project", "") or "")
        tokens = row_tokens(row)
        bucket = project_bucket(project)
        bucket["tokens"] += tokens
        bot_bucket = bucket["bots"].setdefault(
            alias, {"tokens": 0, "spend_usd": 0.0, "api_equivalent_usd": 0.0})
        bot_bucket["tokens"] += tokens
        account_id = _account_id(row, book)
        if not account_id:
            continue
        account = _account_for_row(row, book)
        if account_id not in accounts:
            accounts[account_id] = _empty_account(account)
        acct = accounts[account_id]
        acct["tokens"] += tokens
        acct["tokens_by_project"][project] = (
            acct["tokens_by_project"].get(project, 0) + tokens)
        if account is None:
            continue
        if account.billing == "metered":
            if _cost_kind(row) != usage_mod.SPEND:
                continue
            cost = row_cost_usd(row)
            if cost is None:
                continue
            totals["spend_usd"] += cost
            bucket["spend_usd"] += cost
            bot_bucket["spend_usd"] += cost
            acct["spend_usd"] += cost
        elif account.billing == "plan":
            cost = row_cost_usd(row)
            if cost is None:
                continue
            totals["api_equivalent_usd"] += cost
            bucket["api_equivalent_usd"] += cost
            bot_bucket["api_equivalent_usd"] += cost
            acct["api_equivalent_usd"] += cost

    for account in getattr(book, "accounts", ()):
        if account.billing != "plan":
            continue
        acct = accounts[account.id]
        fee = _number(account.fee_usd_month) or 0.0
        shares = {project: count for project, count in acct["tokens_by_project"].items()
                  if count > 0}
        total_tokens = sum(shares.values())
        allocated: Dict[str, float] = {}
        if total_tokens > 0 and fee > 0:
            for project in sorted(shares):
                amount = fee * shares[project] / total_tokens
                allocated[project] = amount
                bucket = project_bucket(project)
                bucket["plan_fees_usd"] += amount
                totals["plan_fees_usd"] += amount
        acct["allocated_by_project"] = allocated
        acct["allocated_usd"] = sum(allocated.values())
        # A plan with no tokens in the month allocates nothing to projects, but the fee is
        # still real money: report it as unallocated rather than dropping it. A month before
        # the ledger's history has no fee to report: the ledger does not cover it (#724).
        unallocated = fee if total_tokens <= 0 and not before_history else 0.0
        acct["unallocated_usd"] = unallocated
        totals["unallocated_usd"] += unallocated

    uses = plan_use([row for row in all_rows
                     if (_number(_value(row, "started")) is not None
                         and _number(_value(row, "started")) < end)], book)
    for account_id, use in uses.items():
        if account_id in accounts:
            accounts[account_id]["plan_use"] = use

    return {
        "month": key,
        "partial": partial,
        "totals": totals,
        "by_project": {project: by_project[project] for project in sorted(by_project)},
        "accounts": accounts,
        "plan_use": uses,
    }
