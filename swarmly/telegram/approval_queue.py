"""The shared approval request queue for protected-path PRs (#1091).

One request exists for each pull request and head, keyed ``approval-request/<repo>#<n>`` in
the shared state store and written only by the lease holder (the current coordinator).  The
request carries its own state (waiting, ready, approved, dismissed, replaced, closed), the
readiness detail, the card's delivery slot (chat, topic, message id, retry pauses) and the
history of earlier heads so an old card cannot decide a newer head.

This module is pure bookkeeping: the channel does the GitHub reads, Telegram calls and owed
rows.  Every function tolerates missing or older fields so an upgrade never loses a request.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from swarmly.telegram import approval_card as approval_mod

VERSION = 1

WAITING = "waiting"
READY = "ready"
APPROVED = "approved"
DISMISSED = "dismissed"
REPLACED = "replaced"
CLOSED = "closed"
STATES = (WAITING, READY, APPROVED, DISMISSED, REPLACED, CLOSED)
LIVE = (WAITING, READY)

#: Growing pauses after a failed delivery attempt (seconds); the last repeats.
BACKOFF_SECONDS = (30.0, 60.0, 120.0, 300.0, 900.0, 1800.0)

#: How many earlier heads' entries a record keeps.
MAX_ENTRIES = 12

#: The card headers `parse_card_message` recognises (old and new renders).
_HEADER = re.compile(
    r"^(?:⚙️\s+(?:ℹ️|📌|🔑|⚠️|❌)\s+)?"
    r"(?:(?:🔐|✅|⚠️)\s*)?(?:Approval needed|Approval ready|Conflict)\s*—\s*"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)")
_COMMIT = re.compile(r"(?im)^Commit\s+(?:<code>|`)?([0-9a-f]{7,40})(?:</code>|`)?")
_FALLBACK = ("could not be delivered", "no approval is needed for a conflicting head")


def blank_record(repo: str, number: int, now: float = 0.0) -> Dict[str, Any]:
    """A new empty request record for one PR."""
    return {
        "version": VERSION,
        "repo": str(repo or "").strip(),
        "number": int(number),
        "head": "",
        "state": "",
        "owner": "",
        "closed_reason": "",
        "requests": {},
        "created_at": float(now or 0.0),
        "updated_at": float(now or 0.0),
    }


def clean_record(raw: Any, *, repo: str = "", number: int = 0) -> Optional[Dict[str, Any]]:
    """Validate a stored request record, or None when it is unusable or for another PR."""
    if not isinstance(raw, dict):
        return None
    try:
        num = int(raw.get("number") or 0)
    except (TypeError, ValueError):
        return None
    key_repo = str(raw.get("repo") or "").strip()
    if num <= 0 or not key_repo:
        return None
    if repo and key_repo.lower() != str(repo).strip().lower():
        return None
    if number and num != int(number):
        return None
    requests = raw.get("requests")
    if not isinstance(requests, dict):
        requests = {}
    out = dict(raw)
    out["number"] = num
    out["requests"] = {
        str(head): dict(entry) for head, entry in requests.items()
        if isinstance(entry, dict) and str(head).strip()
    }
    out["version"] = VERSION
    return out


def entry_for(record: Any, head: str) -> Optional[Dict[str, Any]]:
    """The per-head request entry in *record*, or None."""
    if not isinstance(record, dict):
        return None
    requests = record.get("requests")
    if not isinstance(requests, dict):
        return None
    entry = requests.get(str(head or ""))
    return entry if isinstance(entry, dict) else None


def current_entry(record: Any) -> Optional[Dict[str, Any]]:
    """The entry for the record's current head, or None."""
    if not isinstance(record, dict):
        return None
    return entry_for(record, str(record.get("head") or ""))


def entry_state(entry: Any) -> str:
    return str((entry or {}).get("state") or "").strip().lower()


def is_live(entry: Any) -> bool:
    return entry_state(entry) in LIVE


def new_entry(request: approval_mod.Request, now: float) -> Dict[str, Any]:
    """A fresh request entry for one head."""
    return {
        "request": approval_mod.request_to_dict(request),
        "state": WAITING,
        "missing": [],
        "wait_reason": "",
        "created_at": float(now or 0.0),
        "updated_at": float(now or 0.0),
        "state_at": float(now or 0.0),
        "approved_at": "",
        "approved_by": "",
        "closed_reason": "",
        "replaced_by": "",
        "card": {},
    }


def request_from_entry(entry: Any) -> Optional[approval_mod.Request]:
    """The :class:`approval_card.Request` an entry names, or None."""
    if not isinstance(entry, dict):
        return None
    return approval_mod.request_from_dict(entry.get("request"))


def blank_card(owner: str = "", chat_id: int = 0, thread_id: Optional[int] = None) -> Dict[str, Any]:
    """The delivery slot of one request entry's card."""
    return {
        "owner": str(owner or "").strip().lower(),
        "chat_id": int(chat_id or 0),
        "thread_id": thread_id,
        "message_id": None,
        "posted_at": 0.0,
        "attempts": 0,
        "next_try": 0.0,
        "last_error": "",
        "pending": "first",
        "ready_card": False,
        "ready_at": 0.0,
        "old_message_ids": [],
        "duplicates": [],
        "cleaned_ids": [],
        "closed": False,
        "closed_at": 0.0,
        "asked_link_for": [],
        "fallback_sent": False,
        "fallback_message_id": None,
        "rejected_ids": [],
    }


def set_state(entry: Dict[str, Any], state: str, now: float, *,
              reason: str = "", replaced_by: str = "",
              approved_at: str = "", approved_by: Any = "") -> bool:
    """Set an entry's state; True when it changed. Keeps the first state_at."""
    state = str(state or "").strip().lower()
    if state not in STATES:
        return False
    changed = entry_state(entry) != state
    if changed:
        entry["state"] = state
        entry["state_at"] = float(now or 0.0)
    if reason or state in (REPLACED, CLOSED, DISMISSED):
        entry["closed_reason"] = str(reason or entry.get("closed_reason") or "")
    if replaced_by:
        entry["replaced_by"] = str(replaced_by)
    if approved_at:
        entry["approved_at"] = str(approved_at)
    if approved_by not in ("", None):
        entry["approved_by"] = approved_by
    if changed:
        entry["updated_at"] = float(now or 0.0)
    return changed


def delay_for(attempts: int) -> float:
    """Seconds to wait after *attempts* failed delivery tries (growing, then capped)."""
    try:
        count = max(1, int(attempts))
    except (TypeError, ValueError):
        count = 1
    return float(BACKOFF_SECONDS[min(count - 1, len(BACKOFF_SECONDS) - 1)])


def queue_failure(card: Dict[str, Any], error: str, now: float) -> None:
    """Record one failed delivery attempt: next try later, error kept for the status."""
    attempt = int(card.get("attempts") or 0) + 1
    card["attempts"] = attempt
    card["last_error"] = str(error or "Telegram refused the message")[:300]
    card["next_try"] = float(now or 0.0) + delay_for(attempt)
    card.setdefault("pending", "first")


def due(card: Dict[str, Any], now: float) -> bool:
    """Whether a queued delivery action is due at *now*."""
    pending = str(card.get("pending") or "")
    if not pending:
        return False
    try:
        next_try = float(card.get("next_try") or 0.0)
    except (TypeError, ValueError):
        next_try = 0.0
    return float(now or 0.0) >= next_try


def parse_card_message(text: Any) -> Optional[Dict[str, Any]]:
    """``{repo, number, short}`` for an approval card's text, or None.

    A text-only fallback is not a card (it was not delivered with buttons / no message id
    confirmation is claimed from it).  Accepts plain Telegram text and the HTML form the
    tests inspect, so a peer observing another bot's card can report it.
    """
    body = str(text or "")
    if not body or any(marker in body.lower() for marker in _FALLBACK):
        return None
    header = _HEADER.search(body.splitlines()[0] if body.splitlines() else body)
    if header is None:
        return None
    commit = _COMMIT.search(body)
    if commit is None:
        return None
    return {"repo": header.group(1).strip(), "number": int(header.group(2)),
            "short": commit.group(1).strip().lower()}


def observation() -> Dict[str, Any]:
    """An empty peer observation record for one observer alias and head."""
    return {"version": 1, "repo": "", "number": 0, "head": "",
            "messages": []}


def add_observation(record: Any, message: Dict[str, Any], *, limit: int = 20) -> Dict[str, Any]:
    """Return *record* with *message* added once, trimmed to *limit* newest entries."""
    base = dict(record) if isinstance(record, dict) else observation()
    messages = [dict(m) for m in (base.get("messages") or []) if isinstance(m, dict)]
    mid = message.get("message_id")
    messages = [m for m in messages if m.get("message_id") != mid]
    messages.append(dict(message))
    base["messages"] = messages[-int(limit):]
    return base
