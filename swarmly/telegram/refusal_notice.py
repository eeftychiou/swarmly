"""Grouped refusal notices (#1120): one line per cause per turn, naming the fix.

A coordinator's reply can carry several ``LINK:``/``ASSIGN:``/``PHASE:`` lines and hand-offs
that the registry or the held-hand-off path refuses for the same cause (for example an item
the admin has not approved yet). Reporting one line per refused line buried the cause and the
button under a wall of lines; this module folds every refusal in a turn by cause, so the
admin sees one line that says what was refused, why, and what resolves it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: ``(key, reason substring, what resolves it)`` in matching order.
_CAUSES: Sequence[Tuple[str, str, str]] = (
    ("not_approved", " is not approved",
     'tap the Approve button on its card (or write "Approve #N")'),
    ("not_placed", "is not placed here",
     "home has been asked to place it"),
    ("not_linked", "is not linked to this topic",
     "LINK the item first"),
    ("not_work", "is not a work item",
     "a reviewer can use a tracking or reference link; a developer needs a work link"),
    ("unknown_phase", "unknown phase",
     "use a phase from the LINK/PHASE syntax"),
    ("unknown_link_role", "unknown link role",
     "use work, tracking or reference"),
    ("unknown_effort", "unknown effort",
     "use effort low, medium or high"),
    ("developer_taken", "already has a developer",
     "assign another bot or item"),
    ("tracked_elsewhere", "is tracked in topic",
     "use that topic or move the item"),
)
_MALFORMED_ACTION = "check the LINK/ASSIGN/PHASE syntax"
_NUMBER = re.compile(r"#\d+|\b\d+\b")
_LINK_LINE = re.compile(r"^\s*LINK:\s*(\S+)", re.I)
_TAIL_NUM = re.compile(r"(?:#|/)(\d+)$")
_UNLINKED = re.compile(r"^(.+?) is not linked to this topic \(LINK: it first\)$")
#: Keep one grouped line under Telegram's message limit, keeping the cause/button first.
_DETAIL_CAP = 3500


def cause_key(reason: Any) -> str:
    """A stable key for the cause a refusal reason names (item numbers folded out)."""
    low = str(reason or "").strip().lower()
    for key, needle, _action in _CAUSES:
        if needle in low:
            return key
    if low.startswith("malformed "):
        return "malformed"
    return "other:" + _NUMBER.sub("#N", low) if low else "other"


def cause_action(key: str) -> str:
    """The fix the admin/coordinator should use for a refusal cause (a button name when one)."""
    for name, _needle, action in _CAUSES:
        if name == key:
            return action
    if key == "malformed":
        return _MALFORMED_ACTION
    return ""


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def group(refusals: Sequence[Tuple[str, str]],
          held: Optional[Sequence[Dict[str, Any]]] = None
          ) -> List[Dict[str, Any]]:
    """Fold refused control lines and held hand-offs into ordered cause groups.

    A refusal for an ``ASSIGN``/``PHASE`` on an item whose ``LINK`` was refused in the same
    turn ("is not linked to this topic") joins that item's ``LINK`` cause, so an unapproved
    slice reports as one cause with the missing ``Part of`` line (#1055).
    """
    groups: List[Dict[str, Any]] = []
    index: Dict[str, Dict[str, Any]] = {}
    link_causes: Dict[str, str] = {}

    def remember_link(line: Any, reason: Any) -> None:
        key = cause_key(reason)
        if key != "not_approved":
            return
        found = _LINK_LINE.match(str(line or ""))
        if found is None:
            return
        token = found.group(1).strip().rstrip(".,;)").lower()
        link_causes[token] = key
        tail = _TAIL_NUM.search(token)
        if tail:
            link_causes[f"#{tail.group(1)}"] = key

    def resolve(reason: Any) -> str:
        key = cause_key(reason)
        if key != "not_linked":
            return key
        found = _UNLINKED.match(str(reason or "").strip())
        if found is None:
            return key
        token = found.group(1).strip().lower()
        mapped = link_causes.get(token)
        if mapped is None:
            tail = _TAIL_NUM.search(token)
            if tail:
                mapped = link_causes.get(f"#{tail.group(1)}")
        return mapped or key

    def bucket(key: str, reason: Any) -> Dict[str, Any]:
        found = index.get(key)
        if found is None:
            found = {"key": key, "reason": _one_line(reason) or "refused",
                     "refusals": [], "held": []}
            index[key] = found
            groups.append(found)
        elif _UNLINKED.match(found["reason"]) and not _UNLINKED.match(_one_line(reason)):
            found["reason"] = _one_line(reason) or found["reason"]
        return found

    for line, reason in refusals or ():
        remember_link(line, reason)
    for line, reason in refusals or ():
        bucket(resolve(reason), reason)["refusals"].append((str(line), str(reason)))
    for item in held or ():
        reason = item.get("reason") or "refused line"
        bucket(resolve(reason), reason)["held"].append(dict(item))
    return groups


def _plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def format_group(item: Dict[str, Any]) -> str:
    """One line for one cause group: count, cause, the fix (button) and what was refused."""
    key = str(item.get("key") or "")
    reason = _one_line(item.get("reason")) or "refused"
    action = cause_action(key)
    refusals = list(item.get("refusals") or ())
    held = list(item.get("held") or ())
    n_ref, n_held = len(refusals), len(held)
    if n_held and not n_ref:
        if n_held == 1:
            entry = held[0]
            head = (f"⚠️ Held hand-off to @{entry.get('handle') or entry.get('peer')} "
                    f"for {entry.get('label') or 'the item'}")
        else:
            head = f"⚠️ Held hand-offs ({n_held})"
        head += f" — {reason}"
        if action:
            head += f"; {action}"
        if n_held > 1:
            head = _with_details(head, [
                f"@{entry.get('handle') or entry.get('peer')} for "
                f"{entry.get('label') or 'the item'}" for entry in held])
        return head
    head = "⚠️ Registry refused "
    if n_ref:
        head += f"{n_ref} {_plural(n_ref, 'line', 'lines')}"
        if n_held:
            head += f" and held {n_held} {_plural(n_held, 'hand-off', 'hand-offs')}"
    else:
        head += f"hand-offs ({n_held})"
    head += f" — {reason}"
    if action:
        head += f"; {action}"
    details = [str(line) for line, _reason in refusals]
    details += [f"Held hand-off to @{entry.get('handle') or entry.get('peer')} for "
                f"{entry.get('label') or 'the item'}" for entry in held]
    return _with_details(head, details)


def _with_details(head: str, details: Sequence[str]) -> str:
    kept: List[str] = []
    length = len(head)
    for index, raw in enumerate(details):
        detail = _one_line(raw)
        step = len(detail) + 2
        if kept and length + step > _DETAIL_CAP:
            kept.append(f"… (+{len(details) - index} more)")
            break
        kept.append(detail)
        length += step
    return head + (": " + "; ".join(kept) if kept else "")


def format_notice(refusals: Sequence[Tuple[str, str]],
                  held: Optional[Sequence[Dict[str, Any]]] = None) -> str:
    """The whole refusal notice: one line per cause (newline-separated when several)."""
    groups = group(refusals, held)
    return "\n".join(format_group(item) for item in groups)


def held_summary(held: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalise held entries for :func:`group` from the hand-off hold records."""
    out: List[Dict[str, Any]] = []
    for item in held or ():
        out.append({
            "handle": item.get("handle") or "",
            "peer": item.get("peer") or "",
            "label": item.get("label") or item.get("ref") or "the item",
            "reason": item.get("reason") or "refused line",
        })
    return out
