"""Price-book check against public price lists, accepted row by row (§7.3, slice 6.8 / #703).

The desk never applies a price automatically. This module parses the public shapes of
LiteLLM's ``model_prices_and_context_window.json`` and OpenRouter's models API, normalizes
their per-token USD figures to USD per million tokens, and diffs them against the rows in
the effective price book. Each changed row becomes a proposal with its current and proposed
rates, its preserved time-of-day windows, and the upstream link; only the proposals an admin
explicitly accepts become store writes (``prices/<id>@<valid_from>``) through
``accept_diff``. The caller performs those writes; nothing here touches the store or a
network (tests use recorded fixtures).

Upstream rates are USD per token (LiteLLM numbers, OpenRouter decimal strings); a missing
rate kind keeps the current row's rate, a value that is negative, non-numeric or not finite
refuses the whole upstream, and a row whose current ``valid_from`` is newer than the
upstream list is left alone rather than rewritten from stale data.
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from swarmly.state import keys as K
from swarmly.telegram import prices as prices_mod

#: The two public price lists (§7.3). A fixture may pass its recorded URL instead.
SOURCE_LITELLM = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
                  "model_prices_and_context_window.json")
SOURCE_OPENROUTER = "https://openrouter.ai/api/v1/models"

#: Which of our adapters publish a given upstream provider's models. A provider may also
#: match its own name as an adapter (e.g. a custom ``dsh`` listing), and callers may override
#: or extend this map with ``adapters=`` on :func:`diff_prices`.
PROVIDER_ADAPTERS: Dict[str, Tuple[str, ...]] = {
    "deepseek": ("dsh", "reasonix"),
    "anthropic": ("claude", "claude_thread"),
    "openai": ("codex", "codex_thread"),
    "google": ("antigravity", "antigravity_thread"),
    "gemini": ("antigravity", "antigravity_thread"),
    "vertex_ai": ("antigravity", "antigravity_thread"),
}

_LITELLM_RATES = (
    ("input_cost_per_token", "in"),
    ("output_cost_per_token", "out"),
    ("cache_read_input_token_cost", "cache_read"),
    ("cache_creation_input_token_cost", "cache_write"),
)
_OPENROUTER_RATES = (
    ("prompt", "in"),
    ("completion", "out"),
    ("input_cache_read", "cache_read"),
    ("cache_read", "cache_read"),
    ("input_cache_write", "cache_write"),
    ("cache_write", "cache_write"),
)
_LITELLM_CHAT_MODES = ("chat", "completion", "responses")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class PriceCheckError(ValueError):
    """An upstream price list, a proposal or an acceptance that cannot be accepted."""


def _date(value: Any, label: str) -> str:
    if isinstance(value, datetime.datetime):
        value = value.date()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return datetime.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise PriceCheckError(f"{label}: expected YYYY-MM-DD, got {value!r}")


def _source_url(value: Any, label: str = "source") -> str:
    if not isinstance(value, str) or not value.strip().startswith(("http://", "https://")):
        raise PriceCheckError(f"{label}: expected an http(s) URL, got {value!r}")
    return value.strip()


def _rate(value: Any, label: str) -> float:
    """One non-negative finite rate from a number or a decimal string."""
    if isinstance(value, bool):
        raise PriceCheckError(f"{label}: expected a number, got {value!r}")
    if isinstance(value, str):
        text = value.strip()
        try:
            number = float(text)
        except ValueError:
            raise PriceCheckError(f"{label}: expected a number, got {value!r}") from None
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise PriceCheckError(f"{label}: expected a number, got {value!r}")
    if not math.isfinite(number) or number < 0:
        raise PriceCheckError(f"{label}: expected a non-negative number, got {value!r}")
    return number


def _per_mtok(value: Any, label: str) -> float:
    """One upstream per-token rate as USD per million tokens (rounded to 9 decimals)."""
    return round(_rate(value, label) * 1_000_000, 9)


def _json_payload(payload: Any, label: str) -> Any:
    if isinstance(payload, (Mapping, list)):
        return payload
    if isinstance(payload, bytes):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PriceCheckError(f"{label}: not UTF-8 JSON: {exc}") from None
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except (ValueError, TypeError) as exc:
            raise PriceCheckError(f"{label}: invalid JSON: {exc}") from None
    raise PriceCheckError(f"{label}: expected JSON text or an object, got {type(payload).__name__}")


@dataclass(frozen=True)
class UpstreamPrice:
    """One model's published rates, normalized to USD per million tokens."""

    source_name: str
    source_url: str
    as_of: str
    provider: str
    model: str
    upstream_id: str
    usd_per_mtok: Dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.source_name, str) or not self.source_name.strip():
            raise PriceCheckError("upstream entry: needs a source name")
        object.__setattr__(self, "source_url", _source_url(self.source_url, "upstream source"))
        object.__setattr__(self, "as_of", _date(self.as_of, "upstream as_of"))
        for name in ("provider", "model", "upstream_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise PriceCheckError(f"upstream entry: needs {name}")
        if not isinstance(self.usd_per_mtok, Mapping):
            raise PriceCheckError("upstream entry: usd_per_mtok must be a mapping")
        rates: Dict[str, float] = {}
        for kind, value in self.usd_per_mtok.items():
            if kind not in prices_mod.RATE_KINDS:
                raise PriceCheckError(f"upstream entry: unknown rate kind {kind!r}")
            rates[kind] = round(_rate(value, f"upstream {self.upstream_id} {kind}"), 9)
        if "in" not in rates or "out" not in rates:
            raise PriceCheckError(f"upstream {self.upstream_id}: needs input and output rates")
        object.__setattr__(self, "usd_per_mtok", rates)


def parse_litellm(payload: Any, *, as_of: Any,
                  source: str = SOURCE_LITELLM) -> List[UpstreamPrice]:
    """Parse LiteLLM's ``model_prices_and_context_window.json`` into normalized rates."""
    data = _json_payload(payload, "litellm")
    if not isinstance(data, Mapping):
        raise PriceCheckError("litellm: expected a JSON object of model prices")
    when = _date(as_of, "litellm as_of")
    url = _source_url(source)
    entries: List[UpstreamPrice] = []
    for raw_key, spec in data.items():
        raw_id = str(raw_key).strip()
        if not isinstance(spec, Mapping):
            raise PriceCheckError(f"litellm model {raw_id!r}: expected an object")
        rates: Dict[str, float] = {}
        for key, kind in _LITELLM_RATES:
            if key not in spec or spec.get(key) is None:
                continue
            rates[kind] = _per_mtok(spec[key], f"litellm {raw_id} {key}")
        if not rates:
            continue                              # metadata entry (e.g. sample_spec)
        mode = spec.get("mode")
        if isinstance(mode, str) and mode.strip().lower() not in _LITELLM_CHAT_MODES:
            continue                              # embeddings/audio/etc, not chat token prices
        prefix, sep, rest = raw_id.partition("/")
        model = rest.strip() if sep else raw_id
        provider = spec.get("litellm_provider")
        provider = (str(provider).strip().lower()
                    if isinstance(provider, str) and provider.strip()
                    else (prefix.strip().lower() if sep else ""))
        entries.append(UpstreamPrice(
            source_name="litellm", source_url=url, as_of=when, provider=provider,
            model=model, upstream_id=raw_id, usd_per_mtok=rates))
    if not entries:
        raise PriceCheckError("litellm: no priced chat models found")
    return entries


def parse_openrouter(payload: Any, *, as_of: Any,
                     source: str = SOURCE_OPENROUTER) -> List[UpstreamPrice]:
    """Parse OpenRouter's models API (``{"data": [...]}``) into normalized rates."""
    data = _json_payload(payload, "openrouter")
    if not isinstance(data, Mapping) or not isinstance(data.get("data"), list):
        raise PriceCheckError("openrouter: expected an object with a data list")
    when = _date(as_of, "openrouter as_of")
    url = _source_url(source)
    entries: List[UpstreamPrice] = []
    for item in data["data"]:
        if not isinstance(item, Mapping):
            raise PriceCheckError("openrouter: every model must be an object")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise PriceCheckError("openrouter: a model has no id")
        raw_id = raw_id.strip()
        prefix, _sep, model = raw_id.partition("/")
        pricing = item.get("pricing")
        if not isinstance(pricing, Mapping):
            raise PriceCheckError(f"openrouter model {raw_id!r}: pricing must be an object")
        rates: Dict[str, float] = {}
        for key, kind in _OPENROUTER_RATES:
            if key not in pricing or pricing.get(key) is None:
                continue
            value = _per_mtok(pricing[key], f"openrouter {raw_id} {key}")
            rates.setdefault(kind, value)
        entries.append(UpstreamPrice(
            source_name="openrouter", source_url=url, as_of=when,
            provider=prefix.strip().lower(), model=model.strip(), upstream_id=raw_id,
            usd_per_mtok=rates))
    if not entries:
        raise PriceCheckError("openrouter: no priced models found")
    return entries


def _model_matches(pattern: str, model: str) -> bool:
    if pattern == model:
        return True
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(model, pattern)
    return False


def diff_prices(book: Any, upstream: Iterable[UpstreamPrice], *,
                adapters: Optional[Mapping[str, Sequence[str]]] = None,
                tolerance: float = 1e-9) -> List[Dict[str, Any]]:
    """Diff normalized upstream prices against the price book's rows, row by row.

    Only rows whose rates differ become proposals; a proposal carries the current and
    proposed rates, the changed kinds, preserved windows, and the upstream source link.
    Kind rates an upstream list does not publish keep the current row's value, and an
    upstream older than the row's ``valid_from`` is ignored.
    """
    table = {key: tuple(value) for key, value in PROVIDER_ADAPTERS.items()}
    for key, value in (adapters or {}).items():
        table[str(key).strip().lower()] = tuple(
            str(item).strip().lower() for item in value)
    rows = list(getattr(book, "prices", ()) or ())
    entries: List[UpstreamPrice] = []
    for entry in upstream or []:
        if not isinstance(entry, UpstreamPrice):
            raise PriceCheckError(
                f"upstream entry must be an UpstreamPrice, got {type(entry).__name__}")
        entries.append(entry)
    entries.sort(key=lambda item: (item.source_name, item.upstream_id, item.as_of))
    proposals: List[Dict[str, Any]] = []
    for current in rows:
        adapter = str(current.adapter or "").strip().lower()
        old_rates = dict(current.usd_per_mtok)
        for entry in entries:
            provider = entry.provider
            allowed = {provider, *(table.get(provider) or ())}
            if adapter not in allowed:
                continue
            if not _model_matches(current.model, entry.model):
                continue
            if entry.as_of < current.valid_from:
                continue                          # stale list never rewrites a newer row
            proposed_rates = dict(old_rates)
            changes: Dict[str, Dict[str, Optional[float]]] = {}
            for kind in prices_mod.RATE_KINDS:
                if kind not in entry.usd_per_mtok:
                    continue
                old = old_rates.get(kind)
                new = entry.usd_per_mtok[kind]
                if old is None or abs(old - new) > tolerance:
                    proposed_rates[kind] = new
                    changes[kind] = {"current": old, "proposed": new}
            if not changes:
                continue
            windows = [window.to_dict() for window in current.windows]
            valid_from = entry.as_of
            ordered_rates = {kind: proposed_rates[kind]
                             for kind in prices_mod.RATE_KINDS if kind in proposed_rates}
            proposal = {
                "proposal_id": (f"{entry.source_name}:{entry.upstream_id}"
                                f"->{current.id}@{valid_from}"),
                "row_id": current.id,
                "adapter": current.adapter,
                "model": current.model,
                "valid_from": valid_from,
                "current": {
                    "usd_per_mtok": {kind: old_rates[kind]
                                     for kind in prices_mod.RATE_KINDS if kind in old_rates},
                    "valid_from": current.valid_from,
                    "source": current.source,
                    "as_of": current.as_of,
                },
                "proposed": {
                    "usd_per_mtok": ordered_rates,
                    "windows": windows,
                    "source": entry.source_url,
                    "as_of": entry.as_of,
                },
                "changes": changes,
                "source": {
                    "name": entry.source_name,
                    "url": entry.source_url,
                    "upstream_id": entry.upstream_id,
                    "as_of": entry.as_of,
                },
                "vendor_source": current.source,
            }
            proposals.append(proposal)
    return proposals


def accept_diff(proposals: Iterable[Mapping[str, Any]],
                accepted_ids: Any) -> List[Dict[str, Any]]:
    """Turn only the accepted proposals into ``prices/<id>@<valid_from>`` store writes.

    Nothing is written here; the caller applies the returned ``key``/``value`` pairs. An
    unknown id is refused, and two accepted proposals that write the same key with different
    values (e.g. disagreeing sources) are refused rather than silently picking one.
    """
    proposal_list = list(proposals or [])
    if isinstance(accepted_ids, str):
        wanted = [accepted_ids]
    else:
        wanted = list(accepted_ids or [])
    if not wanted:
        return []
    by_id: Dict[str, Mapping[str, Any]] = {}
    for proposal in proposal_list:
        if not isinstance(proposal, Mapping):
            raise PriceCheckError("proposal must be a mapping")
        proposal_id = str(proposal.get("proposal_id") or "")
        if not proposal_id or proposal_id in by_id:
            raise PriceCheckError(f"duplicate or missing proposal id {proposal_id!r}")
        by_id[proposal_id] = proposal
    missing = [proposal_id for proposal_id in wanted if proposal_id not in by_id]
    if missing:
        raise PriceCheckError("unknown proposal(s): " + ", ".join(sorted(set(missing))))
    selected = set(wanted)
    changes: List[Dict[str, Any]] = []
    seen: Dict[str, Dict[str, Any]] = {}
    for proposal in proposal_list:
        if proposal["proposal_id"] not in selected:
            continue
        proposed = proposal.get("proposed")
        if not isinstance(proposed, Mapping) or not isinstance(
                proposed.get("usd_per_mtok"), Mapping):
            raise PriceCheckError(f"proposal {proposal['proposal_id']} has no proposed rates")
        row_dict = {
            "id": proposal.get("row_id"),
            "adapter": proposal.get("adapter"),
            "model": proposal.get("model"),
            "valid_from": proposal.get("valid_from"),
            "usd_per_mtok": dict(proposed["usd_per_mtok"]),
            "windows": [dict(window) for window in (proposed.get("windows") or [])],
            "source": str(proposed.get("source") or ""),
            "as_of": str(proposed.get("as_of") or ""),
        }
        try:
            saved = prices_mod.PriceRow.from_dict(
                row_dict, id=row_dict["id"], valid_from=row_dict["valid_from"])
        except prices_mod.PriceBookError as exc:
            raise PriceCheckError(f"proposal {proposal['proposal_id']}: {exc}") from None
        key = K.price(saved.id, saved.valid_from)
        value = saved.to_dict()
        if key in seen:
            if seen[key] != value:
                raise PriceCheckError(f"conflicting accepted proposals for {key}")
            continue
        seen[key] = value
        changes.append({"proposal_id": proposal["proposal_id"], "key": key, "value": value})
    return changes


def check_prices(book: Any, *, litellm: Any = None, openrouter: Any = None, as_of: Any,
                 litellm_source: str = SOURCE_LITELLM,
                 openrouter_source: str = SOURCE_OPENROUTER,
                 adapters: Optional[Mapping[str, Sequence[str]]] = None,
                 tolerance: float = 1e-9) -> List[Dict[str, Any]]:
    """Parse the given public payloads and return the diff proposals (no writes)."""
    if litellm is None and openrouter is None:
        raise PriceCheckError("check_prices: give a litellm and/or openrouter payload")
    entries: List[UpstreamPrice] = []
    if litellm is not None:
        entries.extend(parse_litellm(litellm, as_of=as_of, source=litellm_source))
    if openrouter is not None:
        entries.extend(parse_openrouter(openrouter, as_of=as_of, source=openrouter_source))
    return diff_prices(book, entries, adapters=adapters, tolerance=tolerance)
