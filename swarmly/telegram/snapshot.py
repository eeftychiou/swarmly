"""The per-bot status snapshot a heartbeat carries (round 5 item 8, issue #124).

#82 already answers "is this peer alive?". A command centre (#117) has to answer a different
question -- *what is this bot doing, and is it stuck?* -- so every heartbeat carries one
structured record of it, taken in code, never by a model turn.

Three rules decide the shape.

**One record, two readers.** The snapshot rides the pulse (#82): it is written into the pulse
payload on the durable plane, so a bot that missed a beat still has a fresh-enough record to
render, and :meth:`AgentChannel.status_snapshot` gives the same record in-process.

**No identifiers.** A snapshot is a *status*, not a leak: the topic is named by its discussion
token (``tg-307``, or ``general``), never a chat or thread id, and nothing here carries a token,
a key or a path (#22). The record is small and public-shaped on purpose, because it ends up on
the bus where every peer reads it.

**Stale is a first-class answer.** A bot that died does not publish "I am down": its last
snapshot simply stops being renewed. :meth:`Snapshot.is_stale` says so from the snapshot's age
against the interval it was taken on, and :meth:`Snapshot.line` says which, so a dashboard can
show "no news" instead of pretending the last picture is current.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: Running a turn, or waiting for one.

MAX_QUARANTINE_VOUCHES = 64
_QUARANTINE_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


def _clean_quarantined(raw: Any) -> Tuple[str, ...]:
    """Keep valid 64-char lowercase hex digests, sorted and capped (#958)."""
    if not isinstance(raw, (list, tuple)):
        return ()
    seen = {
        item for item in raw
        if isinstance(item, str) and _QUARANTINE_DIGEST_RE.match(item)
    }
    return tuple(sorted(seen)[:MAX_QUARANTINE_VOUCHES])

_PENDING_FIELDS = ("card_token", "kind", "binding", "short_head",
                   "status", "posted_at", "message_id", "summary")


def _clean_pending_approvals(raw: Any) -> List[Dict[str, Any]]:
    """Whitelist pending Admin inbox card summaries (D2/T5/T6: no chat id, card_url, or raw event)."""
    if not isinstance(raw, (list, tuple)):
        return []
    from swarmly.github.monitor_text import safe_title
    cleaned: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        msg_id = item.get("message_id")
        try:
            posted_at = float(item.get("posted_at") or 0.0)
        except (TypeError, ValueError):
            posted_at = 0.0
        kind_s = str(item.get("kind") or "")[:24]
        is_release = kind_s in ("quarantine_release", "release")
        entry: Dict[str, Any] = {
            "card_token": str(item.get("card_token") or "")[:32],
            "kind": kind_s,
            "binding": "" if is_release else safe_title(str(item.get("binding") or "")),
            "short_head": "" if is_release else str(item.get("short_head") or "")[:12],
            "status": str(item.get("status") or "open")[:24],
            "posted_at": posted_at,
            "message_id": (int(msg_id) if isinstance(msg_id, int) and not isinstance(msg_id, bool)
                           else None),
            "summary": safe_title(str(item.get("summary") or "")),
        }
        cleaned.append(entry)
    return cleaned
IDLE = "idle"
BUSY = "busy"
#: Paused by the admin, or frozen on a quota.
PAUSED = "paused"
FROZEN = "frozen"
#: A turn that has run past its own timeout: working, but not visibly.
STUCK = "stuck"
#: Reported by a *reader* that knows the bot has gone quiet (#82). A bot never says this of
#: itself: a dead bot publishes nothing.
DOWN = "down"

STATES = (IDLE, BUSY, PAUSED, FROZEN, STUCK, DOWN)

#: How many beats may pass before a snapshot is called stale.
MISSED_BEATS = 2
#: Most running turns one snapshot lists (#488): ``limits.max_parallel_turns`` is capped at 8.
MAX_TURNS = 8


@dataclass(frozen=True)
class Snapshot:
    """One bot's state, as of the moment a heartbeat took it."""

    alias: str
    state: str
    #: When this state began, and when the snapshot was taken (wall clock, peer-comparable).
    since: float = 0.0
    at: float = 0.0
    #: The heartbeat interval it was taken on: what "stale" is measured against.
    every: float = 0.0
    #: The discussion, as its token (``general`` when none): never a chat or thread id.
    topic: str = "general"
    #: The turn in flight: how long it has been running, and when it is considered stuck.
    turn_elapsed: float = 0.0
    turn_timeout: float = 0.0
    #: Round 5.5 (#161): how long that turn's CLI has been silent. Elapsed when the adapter
    #: cannot see its output.
    silent: float = 0.0
    #: #488: every running turn, ``(topic token, elapsed, silent)``, longest first. With
    #: ``limits.max_parallel_turns`` above 1 a bot runs several at once; the single fields above
    #: stay filled (from the turn that decides the state) so a peer on an older rev still reads
    #: one. Empty from such a peer, and on an idle bot.
    turns: Tuple[Tuple[str, float, float], ...] = ()
    #: Messages waiting for the turn lock.
    queue: int = 0
    #: Armed WAKE timers: ``(id, next fire at)``.
    wakes: Tuple[Tuple[str, float], ...] = ()
    model: str = ""
    effort: str = ""
    #: What this bot's runtime offers (#373): the model names its CLI last reported and the
    #: effort levels it accepts. A peer reads them so a pick offered for *this* bot is one
    #: this bot can actually take, and never one bot's list shown for another. Empty means
    #: this bot cannot say -- the picker then offers nothing rather than guessing.
    models: Tuple[str, ...] = ()
    efforts: Tuple[str, ...] = ()
    max_parallel_turns: int = 1
    parallels: Tuple[str, ...] = ()
    adopt_max_age_hours: Optional[float] = None
    unreachable_checks: Optional[int] = None
    max_age_days: Optional[float] = None
    max_lifetime_wakes: Optional[int] = None
    monitor_turns_per_hour: Optional[int] = None
    scratch_days: Optional[float] = None
    stall_seconds: Optional[float] = None
    #: #1083: Claude-review settings in force (None: unknown from an older beat).
    claude_reviews: Optional[bool] = None
    review_model: str = ""
    review_effort: str = ""
    review_timeout_seconds: Optional[float] = None
    #: #1083: the identity a bot commits under, so another bot can map a commit author to
    #: the bot's alias in the merge gate.
    git_name: str = ""
    git_email: str = ""
    #: The revision this bot is running, for /diag's "which build is that?".
    rev: str = ""
    uptime: float = 0.0
    restarts: int = 0
    #: The coordinator lease, when this bot holds it (#83).
    term: int = 0
    lease_ends: float = 0.0
    #: Drift metrics for the dashboard's table (#452). None when not reported.
    drift_score: Optional[int] = None
    drift_hard: Optional[int] = None
    drift_resets_today: Optional[int] = None
    drift_standing: Optional[str] = None
    drift_kind: Optional[str] = None
    drift_age: Optional[float] = None
    #: Whether this bot can sign and publish an admin quarantine release (#808).
    can_sign_release: bool = False
    #: Whitelisted summary of pending Admin inbox / approval cards (#951). None = unknown.
    pending_approvals: Optional[List[Dict[str, Any]]] = None
    #: #1060: how many open pending cards this bot has in total; ``pending_approvals`` carries
    #: the newest ones that fit in the status line. None when the beat did not say.
    pending_approvals_total: Optional[int] = None
    #: Sorted, capped SHA-256 digests of quarantines this bot verified from own evidence (#958).
    quarantined: Tuple[str, ...] = ()

    # -- serialisation ---------------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "alias": self.alias, "state": self.state, "since": self.since, "at": self.at,
            "every": self.every, "topic": self.topic,
            "turn_elapsed": self.turn_elapsed, "turn_timeout": self.turn_timeout,
            "silent": self.silent,
            "turns": [{"topic": str(topic), "elapsed": float(elapsed), "silent": float(silent)}
                      for topic, elapsed, silent in self.turns],
            "queue": int(self.queue), "wakes": [[str(i), float(at)] for i, at in self.wakes],
            "model": self.model, "effort": self.effort, "rev": self.rev,
            "models": list(self.models), "efforts": list(self.efforts),
            "max_parallel_turns": int(self.max_parallel_turns),
            "parallels": list(self.parallels),
            "adopt_max_age_hours": self.adopt_max_age_hours,
            "unreachable_checks": self.unreachable_checks,
            "max_age_days": self.max_age_days,
            "max_lifetime_wakes": self.max_lifetime_wakes,
            "monitor_turns_per_hour": self.monitor_turns_per_hour,
            "scratch_days": self.scratch_days,
            "stall_seconds": self.stall_seconds,
            "claude_reviews": self.claude_reviews,
            "review_model": self.review_model,
            "review_effort": self.review_effort,
            "review_timeout_seconds": self.review_timeout_seconds,
            "git_name": self.git_name,
            "git_email": self.git_email,
            "uptime": self.uptime, "restarts": int(self.restarts),
            "term": int(self.term), "lease_ends": self.lease_ends,
            "drift_score": self.drift_score,
            "drift_hard": self.drift_hard,
            "drift_resets_today": self.drift_resets_today,
            "drift_standing": self.drift_standing,
            "drift_kind": self.drift_kind,
            "drift_age": self.drift_age,
            "can_sign_release": bool(self.can_sign_release),
            "pending_approvals": (_clean_pending_approvals(self.pending_approvals)
                                  if self.pending_approvals is not None else None),
            "pending_approvals_total": (int(self.pending_approvals_total)
                                        if self.pending_approvals_total is not None
                                        else None),
            "quarantined": list(_clean_quarantined(self.quarantined)),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Snapshot":
        """A snapshot from its record. A malformed one is refused, never half-read."""
        if not isinstance(data, dict):
            raise ValueError(f"a snapshot must be an object, got {type(data).__name__}")
        alias = data.get("alias")
        state = data.get("state")
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError("a snapshot needs an alias")
        if state not in STATES:
            raise ValueError(f"a snapshot needs a known state (got {state!r})")
        wakes: List[Tuple[str, float]] = []
        for row in data.get("wakes") or []:
            if isinstance(row, (list, tuple)) and len(row) == 2:
                try:
                    wakes.append((str(row[0]), float(row[1])))
                except (TypeError, ValueError):
                    continue
        turns: List[Tuple[str, float, float]] = []
        for row in data.get("turns") or []:
            if isinstance(row, dict) and len(turns) < MAX_TURNS:
                turns.append((str(row.get("topic") or "general"), _num(row.get("elapsed")),
                              _num(row.get("silent"))))
        drift_score = (int(_num(data["drift_score"]))
                       if data.get("drift_score") is not None else None)
        drift_hard = (int(_num(data["drift_hard"]))
                      if data.get("drift_hard") is not None else None)
        drift_resets_today = (int(_num(data["drift_resets_today"]))
                              if data.get("drift_resets_today") is not None else None)
        drift_standing = (str(data["drift_standing"])
                          if data.get("drift_standing") is not None else None)
        drift_kind = (str(data["drift_kind"])
                      if data.get("drift_kind") is not None else None)
        drift_age = (_num(data["drift_age"])
                     if data.get("drift_age") is not None else None)
        return cls(
            alias=alias.strip(), state=str(state),
            since=_num(data.get("since")), at=_num(data.get("at")),
            every=_num(data.get("every")), topic=str(data.get("topic") or "general"),
            turn_elapsed=_num(data.get("turn_elapsed")),
            turn_timeout=_num(data.get("turn_timeout")), silent=_num(data.get("silent")),
            turns=tuple(turns), queue=int(_num(data.get("queue"))), wakes=tuple(wakes),
            model=str(data.get("model") or ""), effort=str(data.get("effort") or ""),
            models=_names(data.get("models")), efforts=_names(data.get("efforts")),
            max_parallel_turns=int(_num(data.get("max_parallel_turns", 1)) or 1),
            parallels=_names(data.get("parallels")),
            adopt_max_age_hours=(float(data["adopt_max_age_hours"])
                                 if data.get("adopt_max_age_hours") is not None else None),
            unreachable_checks=(int(data["unreachable_checks"])
                                if data.get("unreachable_checks") is not None else None),
            max_age_days=(float(data["max_age_days"])
                          if data.get("max_age_days") is not None else None),
            max_lifetime_wakes=(int(data["max_lifetime_wakes"])
                                if data.get("max_lifetime_wakes") is not None else None),
            monitor_turns_per_hour=(int(data["monitor_turns_per_hour"])
                                    if data.get("monitor_turns_per_hour") is not None
                                    else None),
            scratch_days=(float(data["scratch_days"])
                          if data.get("scratch_days") is not None else None),
            stall_seconds=(float(data["stall_seconds"])
                           if data.get("stall_seconds") is not None else None),
            claude_reviews=(bool(data["claude_reviews"])
                            if isinstance(data.get("claude_reviews"), bool) else None),
            review_model=str(data.get("review_model") or ""),
            review_effort=str(data.get("review_effort") or ""),
            review_timeout_seconds=(float(data["review_timeout_seconds"])
                                    if data.get("review_timeout_seconds") is not None
                                    else None),
            git_name=str(data.get("git_name") or ""),
            git_email=str(data.get("git_email") or ""),
            rev=str(data.get("rev") or ""), uptime=_num(data.get("uptime")),
            restarts=int(_num(data.get("restarts"))), term=int(_num(data.get("term"))),
            lease_ends=_num(data.get("lease_ends")),
            drift_score=drift_score, drift_hard=drift_hard,
            drift_resets_today=drift_resets_today, drift_standing=drift_standing,
            drift_kind=drift_kind, drift_age=drift_age,
            can_sign_release=bool(data.get("can_sign_release")),
            pending_approvals=(_clean_pending_approvals(data.get("pending_approvals"))
                               if data.get("pending_approvals") is not None else None),
            pending_approvals_total=_pending_total(
                data.get("pending_approvals_total"), data.get("pending_approvals")),
            quarantined=_clean_quarantined(data.get("quarantined")),
        )

    def pending_count(self) -> Optional[int]:
        """Open pending cards in total: the beat's count, or what its list showed (#1060)."""
        if self.pending_approvals_total is not None:
            return self.pending_approvals_total
        if self.pending_approvals is None:
            return None
        return len(self.pending_approvals)

    # -- reading it ------------------------------------------------------------------
    def age(self, now: float) -> float:
        """Seconds since this snapshot was taken (0 for a clock that went backwards)."""
        return max(0.0, float(now) - float(self.at or 0.0))

    def is_stale(self, now: float, *, missed: int = MISSED_BEATS) -> bool:
        """Whether this snapshot has missed its renewals: what a reader renders as "no news"."""
        if self.every <= 0:
            return False                     # no interval configured: nothing to be late for
        return self.age(now) > self.every * max(1, int(missed))

    def line(self, now: Optional[float] = None) -> str:
        """One line for a dashboard or /status: state, how long, and what is waiting."""
        moment = time.time() if now is None else float(now)
        head = f"{self.alias}:{self.state}"
        if self.state == STUCK:
            # Round 5.5 (#161): "working, but not visibly" now says for how long, so a reader
            # can tell a long think from a hung CLI without waiting for the hard timeout.
            head = (f"{self.alias}:stuck (silent {_duration(self.silent)})" if self.silent
                    else f"{self.alias}:stuck (no output)")
        parts = [head]
        if self.since and moment >= self.since:
            parts.append(f"for {_duration(moment - self.since)}")
        if self.state == BUSY and self.turn_elapsed:
            parts.append(f"turn {_duration(self.turn_elapsed)}"
                         + (f"/{_duration(self.turn_timeout)}" if self.turn_timeout else ""))
        if len(self.turns) > 1:
            # #488: two turns at once are two topics, each with its own clock.
            parts.append(f"{len(self.turns)} turns: " + ", ".join(
                f"{topic} {_duration(elapsed)}" for topic, elapsed, _ in self.turns))
        elif self.topic and self.topic != "general":
            parts.append(self.topic)
        if self.queue:
            parts.append(f"queue={self.queue}")
        if self.wakes:
            parts.append(f"wakes={len(self.wakes)}")
        if self.term:
            parts.append(f"term={self.term}")
        age = self.age(moment)
        parts.append(f"{'stale ' if self.is_stale(moment) else ''}age={_duration(age)}")
        return " ".join(parts)


def _pending_total(value: Any, rows: Any) -> Optional[int]:
    """The beat's total open-card count, never smaller than the list it sent (#1060)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    total = int(value)
    if total < 0:
        return None
    if isinstance(rows, (list, tuple)):
        total = max(total, len(rows))
    return total


def _names(value: Any) -> Tuple[str, ...]:
    """A list of names from a record, short and clean: an unreadable one is an empty one.

    A peer's list is another bot's word, so one malformed entry is dropped rather than
    carried: the picker then offers the names that parsed, never a blank button.
    """
    out: List[str] = []
    for raw in value or ():
        name = str(raw or "").strip()
        if name and len(name) <= 64 and name not in out:
            out.append(name)
    return tuple(out[:24])


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f}m"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def freshest(snapshots: Sequence[Snapshot], alias: str) -> Optional[Snapshot]:
    """The latest snapshot for *alias*: peers' records arrive out of order."""
    mine = [row for row in snapshots if row.alias.strip().lower() == alias.strip().lower()]
    return max(mine, key=lambda row: row.at) if mine else None
