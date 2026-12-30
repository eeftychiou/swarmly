"""Joint home/topic plans (#1069).

A topic coordinator proposes a plan with ``PLAN: #<key>`` and item lines:

    #<n> @<bot> as developer effort high
    #<m> @<bot> as developer effort medium after #<n>

Home answers ``PLAN OK: #<key>`` or sends a changed plan (same item lines plus one
``REASON:`` line). The topic may object once; home's next answer is final. This module
only parses and renders the lines; the channel owns turns, messages and placement.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

PLAN = "PLAN"
PLAN_ANSWER = "PLAN_ANSWER"
MAX_MESSAGES = 4
TIMEOUT_SECONDS = 600.0
EFFORTS = ("low", "medium", "high", "xhigh", "max", "default")
ROLES = ("developer", "reviewer", "qa-tester", "researcher", "coordinator")

_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_REF = r"(?:https?://github\.com/\S+|(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+)"
_HEADER = re.compile(
    rf"^[ \t]*PLAN:[ \t]*({_REF})(?:[ \t]*(?:\||—|--)[ \t]*(.*?))?[ \t]*$")
_PLAN_OK = re.compile(
    rf"^[ \t]*PLAN[ \t]+OK:[ \t]*({_REF})(?:[ \t]*(?:\||—|--)[ \t]*(.*?))?[ \t]*$",
    re.I)
_HEADER_LOOSE = re.compile(r"^[ \t]*PLAN(?:[ \t]+OK)?:", re.I)
_REASON = re.compile(r"^[ \t]*REASON:[ \t]*(.*?)[ \t]*$", re.I)
_ITEM = re.compile(
    rf"^[ \t]*(?:[-*][ \t]+)?({_REF})[ \t]+@(?P<agent>[\w.-]+[^\s<>]*)[ \t]+as[ \t]+"
    r"(?P<role>[\w-]+)[ \t]+effort[ \t]+(?P<effort>low|medium|high|xhigh|max|default)"
    r"(?:[ \t]+after[ \t]+(?P<after>.+?))?[ \t]*$", re.I)
_AFTER_TOKEN = re.compile(_REF)


@dataclass(frozen=True)
class PlanDirective:
    """One ``PLAN:`` block or ``PLAN OK:`` line from a coordinator's reply."""

    kind: str                       # "plan" or "ok"
    ref: str
    items: List[Dict[str, Any]] = field(default_factory=list)
    reason: str = ""


def _without_fences(text: str) -> str:
    return _FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), str(text or ""))


def _after_refs(value: str) -> Tuple[List[str], bool]:
    tokens = _AFTER_TOKEN.findall(str(value or ""))
    leftover = _AFTER_TOKEN.sub("", str(value or ""))
    leftover = re.sub(r"[\s,;]+", "", leftover)
    return tokens, bool(leftover)


def parse_plan_lines(text: str) -> Tuple[List[PlanDirective], List[Tuple[str, str]]]:
    """``(directives, malformed)`` for PLAN/PLAN OK lines outside code fences."""
    body = _without_fences(text)
    lines = body.splitlines()
    out: List[PlanDirective] = []
    malformed: List[Tuple[str, str]] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        ok = _PLAN_OK.match(raw)
        if ok is not None:
            out.append(PlanDirective("ok", ok.group(1).strip().strip("<>"),
                                     reason=str(ok.group(2) or "").strip()))
            index += 1
            continue
        head = _HEADER.match(raw)
        if head is None:
            if _HEADER_LOOSE.match(raw):
                malformed.append((raw.strip(), "PLAN needs one issue reference and item lines"))
            index += 1
            continue
        ref = head.group(1).strip().strip("<>")
        reason = str(head.group(2) or "").strip()
        items: List[Dict[str, Any]] = []
        index += 1
        while index < len(lines):
            line = lines[index]
            if not line.strip():
                index += 1
                continue
            rmatch = _REASON.match(line)
            if rmatch is not None:
                reason = str(rmatch.group(1) or "").strip() or reason
                index += 1
                continue
            imatch = _ITEM.match(line)
            if imatch is None:
                if line.lstrip().startswith("#") or line.lstrip().startswith("- #") \
                        or line.lstrip().startswith("- #".replace("#", "")):
                    malformed.append((line.strip(),
                                      "PLAN item needs `#N @bot as developer effort <effort> [after #N]`"))
                    index += 1
                    continue
                break
            effort = str(imatch.group("effort") or "default").strip().lower()
            role = str(imatch.group("role") or "developer").strip().lower()
            if effort not in EFFORTS:
                malformed.append((line.strip(), f"unknown PLAN effort {effort!r}"))
                index += 1
                continue
            if role not in ROLES:
                malformed.append((line.strip(), f"unknown PLAN role {role!r}"))
                index += 1
                continue
            after_raw = str(imatch.group("after") or "").strip()
            after: List[str] = []
            if after_raw:
                after, bad = _after_refs(after_raw)
                if bad or not after:
                    malformed.append((line.strip(),
                                      f"could not read `after` refs: {after_raw}"))
                    index += 1
                    continue
            items.append({
                "ref": str(imatch.group(1)).strip().strip("<>"),
                "agent": str(imatch.group("agent") or "").strip().lstrip("@"),
                "role": role, "effort": effort,
                "after": after,
            })
            index += 1
        out.append(PlanDirective("plan", ref, items=items, reason=reason))
    return out, malformed


def strip_plan_lines(text: str) -> str:
    """*text* without PLAN/PLAN OK blocks and their item/REASON lines (outside fences)."""
    body = str(text or "")
    out: list = []
    fenced = False
    in_plan = False
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            in_plan = False
            out.append(line)
            continue
        if fenced:
            out.append(line)
            continue
        bare = line.rstrip("\r\n")
        if _PLAN_OK.match(bare) is not None or _HEADER.match(bare) is not None:
            in_plan = True
            continue
        if in_plan:
            if _ITEM.match(bare) is not None or _REASON.match(bare) is not None \
                    or not stripped:
                continue
            in_plan = False
        out.append(line)
    return "".join(out)


def item_ref(repo: str, number: int, *, default_repo: str = "") -> str:
    repo_s = str(repo or "").strip().lower()
    if not default_repo or repo_s == str(default_repo or "").strip().lower():
        return f"#{int(number)}"
    return f"{repo_s}#{int(number)}"


def format_item_line(item: Dict[str, Any], *, default_repo: str = "") -> str:
    ref = item_ref(str(item.get("repo") or ""), int(item.get("number") or 0),
                   default_repo=default_repo)
    line = (f"{ref} @{item.get('agent') or '?'} as {item.get('role') or 'developer'} "
            f"effort {item.get('effort') or 'default'}")
    after = list(item.get("after") or ())
    if after:
        line += " after " + ", ".join(f"#{str(dep).rsplit('#', 1)[-1]}"
                                      for dep in after)
    return line


def format_plan_lines(items: List[Dict[str, Any]], *, default_repo: str = "") -> str:
    return "\n".join(format_item_line(item, default_repo=default_repo)
                     for item in items or ())


def render_plan_post(plan: Dict[str, Any]) -> str:
    """The one plan post in the topic, rendered from the stored plan record."""
    repo = str(plan.get("repo") or "")
    key = f"#{int(plan.get('number') or 0)}"
    lines = [f"📋 Plan {key} — {plan.get('topic_title') or 'this topic'}"]
    items = list(plan.get("items") or ())
    if items:
        lines.append(format_plan_lines(items, default_repo=repo))
    status = str(plan.get("status") or "pending_home")
    reason = str(plan.get("reason") or "").strip()
    if status == "pending_home":
        if plan.get("objected"):
            lines.append("Status: topic objected once; waiting for home's final answer."
                         + (f" Reason: {reason}" if reason else ""))
        elif plan.get("messages", 0) > 1:
            lines.append("Status: waiting for home's answer."
                         + (f" Reason: {reason}" if reason else ""))
        else:
            lines.append("Status: waiting for the home coordinator.")
    elif status == "pending_topic":
        lines.append("Status: home changed the plan"
                     + (f" — {reason}" if reason else "")
                     + "; the topic may object once.")
    elif status == "accepted":
        late = bool(plan.get("late"))
        lines.append("Status: ✅ accepted by home" + (" (late: only items not yet started "
                                                     "were placed)." if late else "."))
        if reason:
            lines.append(f"Home's reason: {reason}")
    elif status == "timeout":
        who = "the topic" if str(plan.get("timeout_from") or "") == "pending_topic" \
            else "home"
        lines.append(f"Status: ⏱ no answer from {who} in 10 minutes — only items home "
                     "already placed in this topic can start; unplaced items keep the "
                     "10-minute ROUTE rule.")
        if reason:
            lines.append(f"Last reason: {reason}")
    else:
        lines.append(f"Status: {status}")
    return "\n".join(lines)
