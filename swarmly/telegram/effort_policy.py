"""Reasoning effort for one assignment, capped by the admin's project maximum (#1070).

A coordinator may set ``effort <level>`` on a developer assignment. The level is resolved
once, when the assignment is recorded: never above the project's maximum (or, until the
admin sets one, above the bot's current effort), never rounded by an adapter above that
maximum, and ignored with a note when the adapter has no effort setting. The same clamp is
applied to the turn's adapter choice, so a later lowering of the maximum still holds.
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Tuple

from swarmly.telegram.config import EFFORT_LEVELS, effort_problem

LEVELS = tuple(EFFORT_LEVELS)
_RANK = {level: index for index, level in enumerate(LEVELS)}

#: Swarmly's effort levels on dsh's (off | low | high | max): medium -> high, xhigh/max -> max.
ADAPTER_ROUNDING = {
    "dsh": {
        "low": "low",
        "medium": "high",
        "high": "high",
        "xhigh": "max",
        "max": "max",
    },
}


def supported_efforts(adapter_type: str, *, has_command: bool = False) -> List[str]:
    """The levels this adapter can accept at all; empty when it has no effort setting."""
    runtime = str(adapter_type or "").strip().lower()
    if has_command or not runtime:
        return []
    return [level for level in LEVELS if effort_problem(runtime, level) is None]


def actual_level(adapter_type: str, level: str,
                 supported: Optional[Iterable[str]] = None) -> Optional[str]:
    """The level the adapter really runs for *level*, or None when it cannot run it."""
    runtime = str(adapter_type or "").strip().lower()
    level = str(level or "").strip().lower()
    if level not in LEVELS:
        return None
    if supported is not None and level not in set(supported):
        return None
    if runtime == "dsh":
        return ADAPTER_ROUNDING["dsh"].get(level)
    if runtime and effort_problem(runtime, level) is not None:
        return None
    if not runtime and supported is None:
        return level
    return level


def _cap_for(maximum: str, current: str) -> Tuple[str, str]:
    """(the level not to exceed, how it reads in a notice)."""
    max_level = str(maximum or "").strip().lower()
    if max_level in _RANK:
        return max_level, f"project maximum is {max_level}"
    cur = str(current or "").strip().lower()
    if cur in _RANK:
        return cur, f"the bot's current effort is {cur}"
    # No explicit current effort is known: the cap does not lower the request; the adapter's
    # own support and rounding still apply.
    return "max", "no current effort is set"


def resolve_effort(
    adapter_type: str,
    requested: str,
    *,
    maximum: str = "",
    current: str = "",
    supported: Optional[Iterable[str]] = None,
    has_command: bool = False,
) -> Tuple[str, str]:
    """``(effective_level_or_empty, note)`` for one assignment.

    The note is "" when the requested level applies unchanged; it explains a lowering or
    says the effort was ignored. An adapter without an effort setting returns ("", note).
    """
    runtime = str(adapter_type or "").strip().lower() or "unknown"
    req = str(requested or "").strip().lower()
    if req in ("", "default"):
        return "", ""
    if req not in _RANK:
        return "", f"effort {requested!r} ignored: not one of {', '.join(LEVELS)}"
    if supported is None:
        support = supported_efforts(runtime, has_command=has_command)
    else:
        support = [str(level).strip().lower() for level in supported
                   if str(level).strip().lower() in _RANK]
    if has_command or not support:
        return "", (f"effort {req} ignored: the {runtime} adapter has no effort setting")
    cap, cap_phrase = _cap_for(maximum, current)
    cap_rank = _RANK[cap]
    start_rank = min(_RANK[req], cap_rank)
    chosen = ""
    for rank in range(start_rank, -1, -1):
        candidate = LEVELS[rank]
        if candidate not in support:
            continue
        actual = actual_level(runtime, candidate, support)
        if actual is None or _RANK.get(actual, 99) > cap_rank:
            continue
        chosen = candidate
        break
    if not chosen:
        return "", f"effort {req} ignored: the {runtime} adapter cannot run an effort within {cap}"
    if chosen == req:
        return chosen, ""
    if _RANK[req] > cap_rank:
        return chosen, f"effort {req} lowered to {chosen}: {cap_phrase}"
    mapped = actual_level(runtime, req, support)
    if req not in support or mapped is None:
        return chosen, (f"effort {req} lowered to {chosen}: the {runtime} adapter has no "
                        f"{req} effort")
    if _RANK.get(mapped, 99) > cap_rank:
        return chosen, (f"effort {req} lowered to {chosen}: the {runtime} adapter rounds "
                        f"{req} to {mapped}, above {cap_phrase}")
    return chosen, f"effort {req} lowered to {chosen}"


def clamp_for_run(
    adapter_type: str,
    level: str,
    *,
    maximum: str = "",
    supported: Optional[Iterable[str]] = None,
    has_command: bool = False,
) -> str:
    """The level a stored assignment may run at now (empty when the adapter ignores it)."""
    runtime = str(adapter_type or "").strip().lower() or "unknown"
    want = str(level or "").strip().lower()
    if want in ("", "default"):
        return ""
    if want not in _RANK:
        return ""
    if supported is None:
        support = supported_efforts(runtime, has_command=has_command)
    else:
        support = [str(item).strip().lower() for item in supported
                   if str(item).strip().lower() in _RANK]
    if has_command or not support:
        return ""
    max_level = str(maximum or "").strip().lower()
    cap_rank = _RANK[max_level] if max_level in _RANK else len(LEVELS) - 1
    start_rank = min(_RANK[want], cap_rank)
    for rank in range(start_rank, -1, -1):
        candidate = LEVELS[rank]
        if candidate not in support:
            continue
        actual = actual_level(runtime, candidate, support)
        if actual is not None and _RANK.get(actual, 99) <= cap_rank:
            return candidate
    return ""
