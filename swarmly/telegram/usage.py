"""The turn ledger behind ``/usage``: one row per model turn (issue #125).

A bot that cannot say what it spent is a bot whose spending the admin has to guess at. Every
turn already knows what it cost when the runtime says so -- Claude reports ``total_cost_usd``,
Codex reports input tokens -- so the ledger records what was reported and, where a runtime is
silent, records **unknown** rather than a zero that would read as free.

Three rules shape it.

**Durable, and bounded.** Rows are appended to a JSONL file beside the transport's other state
and survive a restart. The file is capped: past :data:`MAX_ROWS` the oldest rows are dropped and
the drop is *counted*, so the summary can say "the ledger starts at ..." instead of implying it
saw everything.

**Reported, never guessed.** ``tokens_in``/``tokens_out``/``cost_usd`` are ``None`` when the
runtime did not say, and every rendering says "unknown" for them. A missing number is a fact
about the runtime, not a licence to interpolate.

**No identifiers.** A row names the discussion by its token (``tg-307``, or ``general``), the
model by name, and nothing else: no chat ids, no tokens, no paths (#22). The rendering is safe
to post in the group and to hand to a dashboard (#117).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from swarmly.telegram import prices as prices_mod

#: Rows kept on disk. A busy round is tens of rows; this is a fortnight of a very busy bot.
MAX_ROWS = 2000

#: Spool wire (#701): at most this many compact rows per pulse, in a whole Telegram pulse
#: line of at most this many UTF-16 code units (the cap leaves room below Telegram's 4096).
SPOOL_BATCH = 10
SPOOL_MAX_PULSE_CHARS = 3800
#: Wire field length caps (#701 security): the id may be a uuid or the legacy digest.
SPOOL_ID_CHARS = 64
SPOOL_TEXT_CHARS = 128

#: Outcomes a row can have. ``ok`` is a completed turn; the rest explain themselves.
OK = "ok"
ERROR = "error"
STOPPED = "stopped"
NO_REPLY = "no-reply"

#: What a reported cost means (dashboard v2 §7.2): money actually spent, or what a plan
#: runtime's tokens would have cost at list price. A row without a kind stays ``None``.
SPEND = "spend"
API_EQUIVALENT = "api_equivalent"
COST_KINDS = (SPEND, API_EQUIVALENT)


@dataclass(frozen=True)
class Entry:
    """One model turn, as it happened."""

    alias: str
    started: float
    ended: float = 0.0
    topic: str = "general"
    outcome: str = OK
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    #: Reported cost in USD, when the runtime exposes it. Never estimated.
    cost_usd: Optional[float] = None
    model: str = ""
    #: What the runtime says is left, when it says anything at all.
    quota_left: Optional[float] = None
    quota_resets_at: Optional[float] = None
    #: Billing context at turn time: project key and role ("" for General), adapter type and
    #: billing account (dashboard v2 §7.2).
    project: str = ""
    role: str = ""
    adapter: str = ""
    account: str = ""
    #: Token kinds kept apart; a kind the adapter does not report is ``None``, never 0.
    #: ``tokens_in`` stays the sum of the reported input kinds for older readers;
    #: ``tokens_reasoning`` is already included in ``tokens_out`` (do not add it again).
    tokens_fresh_in: Optional[int] = None
    tokens_cache_read: Optional[int] = None
    tokens_cache_write: Optional[int] = None
    tokens_reasoning: Optional[int] = None
    #: A uuid made at turn start: the desk's de-duplication key (§7.4).
    turn_id: str = ""
    #: ``spend`` or ``api_equivalent``; missing stays ``None``.
    cost_kind: Optional[str] = None
    #: Computed cost estimate and the price row that was used (§7.3). ``cost_est_approx``
    #: is true when a folded/unreportable token kind was priced at its folded total.
    cost_est_usd: Optional[float] = None
    cost_est_approx: bool = False
    price_id: str = ""

    def __post_init__(self) -> None:
        parts = (self.tokens_fresh_in, self.tokens_cache_read, self.tokens_cache_write)
        # A partial split must not overwrite a reported total (a runtime may report a cache
        # hit inside prompt_tokens, which is the better number): recompute only when there
        # is no total yet, or when all three input kinds are reported.
        if any(part is not None for part in parts) and (
                self.tokens_in is None or all(part is not None for part in parts)):
            object.__setattr__(self, "tokens_in",
                               sum(part for part in parts if part is not None))

    @property
    def duration(self) -> float:
        return max(0.0, (self.ended or self.started) - self.started)

    def to_dict(self) -> Dict[str, Any]:
        return {"alias": self.alias, "started": self.started, "ended": self.ended,
                "topic": self.topic, "outcome": self.outcome, "tokens_in": self.tokens_in,
                "tokens_fresh_in": self.tokens_fresh_in,
                "tokens_cache_read": self.tokens_cache_read,
                "tokens_cache_write": self.tokens_cache_write,
                "tokens_out": self.tokens_out, "tokens_reasoning": self.tokens_reasoning,
                "cost_usd": self.cost_usd, "cost_kind": self.cost_kind,
                "cost_est_usd": self.cost_est_usd,
                "cost_est_approx": self.cost_est_approx, "price_id": self.price_id,
                "model": self.model, "project": self.project, "role": self.role,
                "adapter": self.adapter, "account": self.account, "turn_id": self.turn_id,
                "quota_left": self.quota_left, "quota_resets_at": self.quota_resets_at}

    @classmethod
    def from_dict(cls, data: Any) -> "Entry":
        if not isinstance(data, dict):
            raise ValueError(f"a ledger row must be an object, got {type(data).__name__}")
        alias = data.get("alias")
        started = data.get("started")
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError("a ledger row needs an alias")
        if isinstance(started, bool) or not isinstance(started, (int, float)):
            raise ValueError("a ledger row needs 'started' (epoch seconds)")
        return cls(alias=alias.strip(), started=float(started),
                   ended=_number(data.get("ended")) or 0.0,
                   topic=str(data.get("topic") or "general"),
                   outcome=str(data.get("outcome") or OK),
                   tokens_in=_count(data.get("tokens_in")),
                   tokens_fresh_in=_count(data.get("tokens_fresh_in")),
                   tokens_cache_read=_count(data.get("tokens_cache_read")),
                   tokens_cache_write=_count(data.get("tokens_cache_write")),
                   tokens_out=_count(data.get("tokens_out")),
                   tokens_reasoning=_count(data.get("tokens_reasoning")),
                   cost_usd=_money(data.get("cost_usd")),
                   cost_kind=_cost_kind(data.get("cost_kind")),
                   cost_est_usd=_money(data.get("cost_est_usd")),
                   cost_est_approx=data.get("cost_est_approx") is True,
                   price_id=str(data.get("price_id") or ""),
                   model=str(data.get("model") or ""),
                   project=str(data.get("project") or ""),
                   role=str(data.get("role") or ""),
                   adapter=str(data.get("adapter") or ""),
                   account=str(data.get("account") or ""),
                   turn_id=str(data.get("turn_id") or ""),
                   quota_left=_money(data.get("quota_left")),
                   quota_resets_at=_number(data.get("quota_resets_at")))

    @classmethod
    def from_reply(cls, *, alias: str, started: float, ended: float, topic: str,
                   reply: Any) -> "Entry":
        """A row from an adapter reply: the meta it reported, and nothing it did not.

        Adapters differ in what they report (Claude a cost, Codex input tokens), so every field
        is read defensively and left ``None`` when absent.
        """
        meta: Dict[str, Any] = dict(getattr(reply, "meta", None) or {})
        ok = bool(getattr(reply, "ok", False))
        outcome = OK if ok else (STOPPED if meta.get("stopped") else ERROR)
        if not ok and meta.get("timed_out"):
            outcome = ERROR
        if reply is not None and getattr(reply, "empty", False) is True:
            outcome = NO_REPLY
        return cls(
            alias=alias, started=started, ended=ended or started, topic=topic or "general",
            outcome=outcome,
            tokens_in=_count(meta.get("tokens_in") if meta.get("tokens_in") is not None
                             else meta.get("input_tokens")),
            tokens_fresh_in=_count(meta.get("tokens_fresh_in")),
            tokens_cache_read=_count(meta.get("tokens_cache_read")),
            tokens_cache_write=_count(meta.get("tokens_cache_write")),
            tokens_out=_count(meta.get("tokens_out") if meta.get("tokens_out") is not None
                              else meta.get("output_tokens")),
            tokens_reasoning=_count(meta.get("tokens_reasoning")),
            cost_usd=_money(meta.get("cost_usd") if meta.get("cost_usd") is not None
                            else meta.get("total_cost_usd")),
            cost_kind=_cost_kind(meta.get("cost_kind")),
            model=str(meta.get("model") or ""),
            turn_id=str(meta.get("turn_id") or ""),
            quota_left=_money(meta.get("quota_left")),
            quota_resets_at=_number(meta.get("quota_resets_at")))


#: Price rate kind for each ledger input kind (§7.3); ``tokens_reasoning`` is already
#: inside ``tokens_out`` and is never added on top.
_INPUT_RATES: Tuple[Tuple[str, str], ...] = (
    ("tokens_fresh_in", "in"),
    ("tokens_cache_read", "cache_read"),
    ("tokens_cache_write", "cache_write"),
)


@dataclass(frozen=True)
class CostEstimate:
    """A turn's computed cost estimate, with the price row used and its approx mark."""

    cost_est_usd: Optional[float] = None
    price_id: str = ""
    approx: bool = False


def cost_kind_for_billing(billing: Optional[str],
                          reported: Optional[str] = None) -> Optional[str]:
    """What a turn's cost means, from its account's billing (§7.1/§7.2).

    A plan account's turn is always ``api_equivalent`` -- even when a runtime reports a
    dollar cost -- so it can never land in Spend; a metered account's turn is ``spend``.
    With no account assigned the adapter-reported kind (if any) is kept.
    """
    mode = str(billing or "").strip().lower()
    if mode == "plan":
        return API_EQUIVALENT
    if mode == "metered":
        return SPEND
    return _cost_kind(reported)


def estimate_cost(entry: Entry, book: Any, *,
                  capabilities: Optional[Iterable[str]] = None) -> CostEstimate:
    """Cost estimate for one turn from the price book at the turn's start time (§7.3).

    The price row is matched by adapter + model, latest ``valid_from`` not after the turn's
    start; its UTC window is chosen by the turn's start. A reported positive count for a
    kind the price row does not rate makes the whole estimate ``None`` -- never a partial
    sum; a reported zero needs no rate. Unknown tokens (no input total, or no output) also
    give ``None``. A kind the adapter cannot report is priced at its folded ``in`` total
    and the estimate is marked approx, as is a folded residual in ``tokens_in``. No matching
    row gives ``None`` with an empty ``price_id``.
    """
    row = book.price_for(entry.adapter, entry.model, entry.started) if book is not None else None
    if row is None:
        return CostEstimate()
    if capabilities is None:
        from swarmly.telegram.adapters import TOKEN_CAPABILITIES
        capabilities = TOKEN_CAPABILITIES.get(str(entry.adapter or "").strip().lower(), ())
    capable = set(capabilities)
    rates = row.usd_per_mtok
    window = prices_mod.window_for(row, entry.started)
    pieces: List[Tuple[int, float]] = []
    approx = False
    split_total = 0
    any_split = False
    for kind, rate_kind in _INPUT_RATES:
        value = getattr(entry, kind)
        if value is not None:
            any_split = True
            split_total += value
            if value > 0:
                if rate_kind not in rates:
                    return CostEstimate(None, row.key, False)
                pieces.append((value, rates[rate_kind]))
        elif kind not in capable:
            # The adapter cannot report this kind: its tokens stay folded in tokens_in.
            approx = True
    if any_split:
        residual = (entry.tokens_in - split_total
                    if entry.tokens_in is not None and entry.tokens_in > split_total else 0)
    else:
        if entry.tokens_in is None:
            return CostEstimate(None, row.key, False)
        residual = entry.tokens_in
    if residual > 0:
        if "in" not in rates:
            return CostEstimate(None, row.key, False)
        pieces.append((residual, rates["in"]))
        approx = True
    if entry.tokens_out is None:
        return CostEstimate(None, row.key, False)
    if entry.tokens_out > 0:
        if "out" not in rates:
            return CostEstimate(None, row.key, False)
        pieces.append((entry.tokens_out, rates["out"]))
    total = sum(tokens * rate for tokens, rate in pieces) * window.multiplier / 1_000_000.0
    return CostEstimate(total, row.key, approx)


class Ledger:
    """The rows on disk, appended durably and rotated so the file cannot grow without end."""

    def __init__(self, path: Optional[Path], *, alias: str = "", max_rows: int = MAX_ROWS,
                 clock: Any = None) -> None:
        self.path = Path(path) if path is not None else None
        self.alias = alias
        self.max_rows = max(1, int(max_rows))
        self.clock = clock or time.time
        self.entries: List[Entry] = []
        #: Rows dropped by rotation, so a summary can say where its history really starts.
        self.dropped = 0
        self._load()

    # -- storage --------------------------------------------------------------------
    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:                                  # pragma: no cover - unreadable file
            return
        rows: List[Entry] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(Entry.from_dict(json.loads(line)))
            except (ValueError, TypeError):
                continue                                  # one bad row does not lose the rest
        if len(rows) > self.max_rows:                     # rotate what an older build left
            self.dropped += len(rows) - self.max_rows
            rows = rows[-self.max_rows:]
        self.entries = rows

    def _write_all(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}")
            tmp.write_text("".join(json.dumps(row.to_dict(), sort_keys=True) + "\n"
                                   for row in self.entries), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:                                   # pragma: no cover - a full disk
            pass

    # -- writing -------------------------------------------------------------------
    def append(self, entry: Entry) -> Entry:
        """Record one turn. Past the cap the oldest rows go, and the loss is counted."""
        self.entries.append(entry)
        if len(self.entries) > self.max_rows:
            drop = len(self.entries) - self.max_rows
            self.dropped += drop
            del self.entries[:drop]
            self._write_all()                             # a rotation rewrites, it does not append
            return entry
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry.to_dict(), sort_keys=True) + "\n")
            except OSError:                                # pragma: no cover - a full disk
                pass
        return entry

    def clear(self) -> None:
        self.entries = []
        self.dropped = 0
        self._write_all()

    # -- reading -------------------------------------------------------------------
    def since(self, moment: float) -> List[Entry]:
        return [row for row in self.entries if row.started >= moment]

    # -- the desk spool cursor (#701) --------------------------------------------------
    def spool_rows(self) -> List[Tuple[str, Entry]]:
        return [(entry_spool_id(entry), entry) for entry in self.entries]

    def cursor(self) -> Optional[str]:
        rows = self.spool_rows()
        return rows[-1][0] if rows else None

    def unacked(self, ack: str = "") -> List[Tuple[str, Entry]]:
        return spool_after(self.entries, ack)

    def totals(self, moment: float = 0.0) -> Dict[str, Any]:
        """Tokens and cost over the rows since *moment*, with unknowns still unknown.

        A total is only a number when every row it covers reported one: one silent runtime
        among ten is enough to make the sum a guess, so the summary says how many rows were
        known instead.
        """
        rows = self.since(moment)
        if not rows:
            # Nothing ran, so nothing was spent: zero is known, not unknown (a pulse beat with
            # no turn read as all nulls).
            return {"turns": 0, "ok": 0, "failed": 0, "tokens_in": 0, "tokens_out": 0,
                    "cost_usd": 0.0, "cost_known": 0, "tokens_in_known": 0,
                    "tokens_out_known": 0, "since": moment}
        known_cost = [row.cost_usd for row in rows if row.cost_usd is not None]
        known_in = [row.tokens_in for row in rows if row.tokens_in is not None]
        known_out = [row.tokens_out for row in rows if row.tokens_out is not None]
        return {
            "turns": len(rows),
            "ok": sum(1 for row in rows if row.outcome == OK),
            "failed": sum(1 for row in rows if row.outcome not in (OK, NO_REPLY)),
            "tokens_in": sum(known_in) if known_in else None,
            "tokens_out": sum(known_out) if known_out else None,
            "cost_usd": round(sum(known_cost), 4) if known_cost else None,
            # Each side is counted on its own: a runtime that reports input only (Codex) must
            # not make the output column look more covered than it is (#125 review).
            "cost_known": len(known_cost),
            "tokens_in_known": len(known_in), "tokens_out_known": len(known_out),
            "since": moment,
        }

    def quota(self) -> Tuple[Optional[float], Optional[float]]:
        """What the runtime last said about quota: ``(left, resets_at)``, or unknowns."""
        for row in reversed(self.entries):
            if row.quota_left is not None or row.quota_resets_at is not None:
                return row.quota_left, row.quota_resets_at
        return None, None

    def render(self, *, now: Optional[float] = None, since_boot: Optional[float] = None,
               limit: int = 8) -> str:
        """The ``/usage`` answer: today, since boot, quota, and the last few turns."""
        moment = self.clock() if now is None else float(now)
        start_of_day = moment - (moment % 86400)           # UTC days: no local path, no tz data
        today = self.totals(start_of_day)
        lines = [f"USAGE {self.alias} turns={len(self.entries)}"
                 + (f" dropped={self.dropped}" if self.dropped else "")]
        lines.append("today: " + _totals_line(today))
        if since_boot is not None:
            lines.append("since boot: " + _totals_line(self.totals(float(since_boot))))
        left, resets = self.quota()
        when = time.strftime("%H:%MZ", time.gmtime(resets)) if resets else "unknown"
        lines.append(f"quota left={_tokens(left)} resets={when}"
                     if left is not None or resets else "quota: unknown (not reported)")
        latest = self.entries[-max(1, int(limit)):]
        if latest:
            lines.append("last: " + ", ".join(
                f"{time.strftime('%H:%M', time.gmtime(row.started))} "
                f"{row.topic}:{row.outcome}" for row in latest))
        if self.dropped:
            lines.append(f"ledger starts at "
                         f"{time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(self.entries[0].started))}"
                         f" ({self.dropped} older rows dropped)")
        return "\n".join(lines)


# -- spool wire (#701) ---------------------------------------------------------------
#: Short wire keys -> Entry fields. The long Entry.to_dict keys are accepted too so a
#: sender/tester can send a full row; the encoder always emits the compact short keys.
_SPOOL_KEYS: Tuple[Tuple[str, str], ...] = (
    ("id", "turn_id"), ("s", "started"), ("e", "ended"), ("o", "outcome"),
    ("t", "topic"), ("m", "model"), ("p", "project"), ("r", "role"), ("a", "adapter"),
    ("c", "account"), ("n", "tokens_in"), ("f", "tokens_fresh_in"),
    ("cr", "tokens_cache_read"), ("cw", "tokens_cache_write"), ("no", "tokens_out"),
    ("nr", "tokens_reasoning"), ("u", "cost_usd"), ("k", "cost_kind"),
    ("ce", "cost_est_usd"), ("ap", "cost_est_approx"), ("pi", "price_id"),
    ("ql", "quota_left"), ("qr", "quota_resets_at"),
)
_SPOOL_SHORT = dict(_SPOOL_KEYS)
_SPOOL_FULL = {field: field for _, field in _SPOOL_KEYS}
_SPOOL_ALLOWED = set(_SPOOL_SHORT) | set(_SPOOL_FULL) | {"alias"}
_SPOOL_COUNT_FIELDS = frozenset(("tokens_in", "tokens_fresh_in", "tokens_cache_read",
                                 "tokens_cache_write", "tokens_out", "tokens_reasoning"))


def _norm_alias(value: Any) -> str:
    return str(value or "").strip().lstrip("@").lower()


def entry_spool_id(entry: Entry) -> str:
    """The stable spool id of a row: its turn_id, or a deterministic id for old rows."""
    turn_id = str(entry.turn_id or "").strip()
    if turn_id:
        return turn_id
    canonical = json.dumps(entry.to_dict(), sort_keys=True, separators=(",", ":"))
    return "lg_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]


def spool_cursor(entries: Iterable[Entry]) -> Optional[str]:
    """The id of the last row in append order, or None for an empty spool."""
    last: Optional[str] = None
    for entry in entries:
        last = entry_spool_id(entry)
    return last


def spool_after(entries: Iterable[Entry], ack: str = "") -> List[Tuple[str, Entry]]:
    """Rows after *ack* in append order; an unknown/rotated ack returns all retained rows."""
    rows = [(entry_spool_id(entry), entry) for entry in entries]
    acked = str(ack or "").strip()
    if acked:
        for index, (spool_id, _entry) in enumerate(rows):
            if spool_id == acked:
                return rows[index + 1:]
        return rows
    return rows


def to_spool_row(entry: Entry) -> Dict[str, Any]:
    """Encode an Entry for the pulse wire: short keys, defaults/nulls omitted, zeros kept."""
    wire: Dict[str, Any] = {"id": entry_spool_id(entry), "s": float(entry.started)}
    if entry.ended:
        wire["e"] = float(entry.ended)
    if entry.outcome and entry.outcome != OK:
        wire["o"] = entry.outcome
    if entry.topic and entry.topic != "general":
        wire["t"] = entry.topic
    for short, field_name in _SPOOL_KEYS:
        if short in ("id", "s", "e", "o", "t"):
            continue
        value = getattr(entry, field_name)
        if field_name == "cost_est_approx":
            if value is True:
                wire[short] = True
            continue
        if value is None or value == "":
            continue
        wire[short] = value
    return wire


def _spool_text(raw: Dict[str, Any], field_name: str, default: str = "") -> str:
    value = raw.get(field_name, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if len(value) > SPOOL_TEXT_CHARS:
        raise ValueError(f"{field_name} is longer than {SPOOL_TEXT_CHARS} chars")
    return value


def _spool_number(raw: Dict[str, Any], field_name: str, *, required: bool = False,
                  integer: bool = False) -> Optional[float]:
    if field_name not in raw or raw.get(field_name) is None:
        if required:
            raise ValueError(f"{field_name} is required")
        return None
    value = raw.get(field_name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field_name} must be finite and non-negative")
    if integer:
        if not number.is_integer():
            raise ValueError(f"{field_name} must be an integer")
        return int(number)
    return number


def from_spool_row(data: Any, *, alias: str) -> Entry:
    """Decode and validate one spool wire row (#701).

    The desk credits the row to the verified sender *alias*, never the body. Raises
    ValueError on an unknown key, an over-long string, a non-finite/negative number, a
    missing id, or an embedded alias that conflicts with the sender.
    """
    if not isinstance(data, dict):
        raise ValueError("a spool row must be an object")
    sender = _norm_alias(alias)
    if not sender:
        raise ValueError("a spool row needs a verified sender alias")
    fields: Dict[str, Any] = {}
    for key, value in data.items():
        if key not in _SPOOL_ALLOWED:
            raise ValueError(f"unknown spool field {key!r}")
        field_name = _SPOOL_SHORT.get(key, _SPOOL_FULL.get(key, key))
        if field_name in fields and fields[field_name] != value:
            raise ValueError(f"conflicting values for {field_name}")
        fields[field_name] = value
    embedded = fields.pop("alias", None)
    if embedded is not None:
        if not isinstance(embedded, str) or len(embedded) > SPOOL_TEXT_CHARS:
            raise ValueError("alias must be a short string")
        if _norm_alias(embedded) != sender:
            raise ValueError("the row alias conflicts with the verified sender")
    turn_id = fields.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise ValueError("turn_id is required")
    if len(turn_id) > SPOOL_ID_CHARS:
        raise ValueError(f"turn_id is longer than {SPOOL_ID_CHARS} chars")
    values: Dict[str, Any] = {
        "alias": str(alias).strip(),
        "started": _spool_number(fields, "started", required=True),
        "ended": _spool_number(fields, "ended") or 0.0,
        "topic": _spool_text(fields, "topic") or "general",
        "outcome": _spool_text(fields, "outcome") or OK,
        "turn_id": turn_id.strip(),
    }
    for field_name in ("model", "project", "role", "adapter", "account", "price_id"):
        values[field_name] = _spool_text(fields, field_name)
    cost_kind = _spool_text(fields, "cost_kind")
    values["cost_kind"] = _cost_kind(cost_kind)
    if cost_kind and values["cost_kind"] is None:
        raise ValueError("cost_kind is not a known kind")
    for field_name in _SPOOL_COUNT_FIELDS:
        values[field_name] = _spool_number(fields, field_name, integer=True)
    for field_name in ("cost_usd", "cost_est_usd", "quota_left", "quota_resets_at"):
        values[field_name] = _spool_number(fields, field_name)
    approx = fields.get("cost_est_approx", False)
    if not isinstance(approx, bool):
        raise ValueError("cost_est_approx must be a boolean")
    values["cost_est_approx"] = approx
    return Entry(**values)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _count(value: Any) -> Optional[int]:
    number = _number(value)
    return int(number) if number is not None and number >= 0 else None


def _money(value: Any) -> Optional[float]:
    number = _number(value)
    return round(number, 6) if number is not None and number >= 0 else None


def _cost_kind(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    kind = value.strip().lower()
    return kind if kind in COST_KINDS else None


def _tokens(value: Optional[int]) -> str:
    return "unknown" if value is None else str(int(value))


def _money_text(value: Optional[float]) -> str:
    return "unknown" if value is None else f"${value:.4f}"


def _totals_line(totals: Dict[str, Any]) -> str:
    """One line for a window: turns, tokens and cost, each saying how much was reported."""
    turns = totals["turns"]
    return (f"{turns} turns, in={_partial(totals['tokens_in'], totals['tokens_in_known'], turns)} "
            f"out={_partial(totals['tokens_out'], totals['tokens_out_known'], turns)} "
            f"cost={_partial_money(totals['cost_usd'], totals['cost_known'], turns)}")


def _partial(value: Optional[int], known: int, turns: int) -> str:
    """A token total that says how much of it was reported.

    `in=7` over ten turns where the runtimes said nothing about nine is not a total: it is the
    sum of the one row that spoke. A number is printed as a total only when every row it covers
    reported one; otherwise the count of reporting rows sits beside it (#125 review).
    """
    if value is None:
        return f"unknown (0/{turns} reported)" if turns else "unknown"
    if known >= turns:
        return str(int(value))
    return f"{int(value)} ({known}/{turns} reported)"


def _partial_money(value: Optional[float], known: int, turns: int) -> str:
    if value is None:
        return f"unknown (0/{turns} reported)" if turns else "unknown"
    if known >= turns:
        return f"${value:.4f}"
    return f"${value:.4f} ({known}/{turns} reported)"
