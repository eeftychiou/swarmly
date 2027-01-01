"""Tracking-issue grouping and dependency ordering for approved items (#1071).

Pure helpers: read a tracking issue's task list, an item's ``Part of #N`` and an item's
``Depends on:`` lines. Channel code turns these into topic links and waits; GitHub text
only groups or delays an item, it never approves one.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Item = Tuple[str, int]

_ISSUE_URL = re.compile(
    r"https?://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d{1,7})\b", re.I)
_REPO_HASH = re.compile(
    r"(?<![\w/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,7})\b")
_BARE = re.compile(r"(?<![\w/])#(\d{1,7})\b")
_CHECKBOX_LINE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*(.*)$", re.M)
_PART_OF = re.compile(
    r"\bPart\s+of\s*:?\s*(https?://[^\s<>)\]]+|"
    r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d{1,7}|#\d{1,7})", re.I)
_DEPENDS_LINE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?Depends[ \t]+on[ \t]*:[ \t]*(.*?)[ \t]*$", re.M | re.I)
_HASH_REF = re.compile(r"^#(\d{1,7})$")
_REPO_REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,7})$")
_PR_PREFIX = re.compile(r"(?i)(?:\bPR\s*#?|/pull/)\s*$")
#: ``Depends on: none``, plain or wrapped in markdown emphasis/code.
_NONE_VALUE = re.compile(r"(?i)[\s*_`~]*none[\s*_`~.]*")


def extract_refs(text: str, default_repo: str = "", *, own: int = 0) -> List[Item]:
    """GitHub ``(repo, number)`` items named in *text*, in order, de-duplicated."""
    body = str(text or "")
    repo_default = str(default_repo or "").strip().lower()
    found: List[Tuple[int, str, int]] = []
    used: List[Tuple[int, int]] = []

    def add(pos: int, repo: str, number: int) -> None:
        repo_s = str(repo or "").strip().lower()
        number = int(number)
        if not repo_s or "/" not in repo_s or number <= 0 or number == int(own or 0):
            return
        if not any(row[1] == repo_s and row[2] == number for row in found):
            found.append((pos, repo_s, number))

    for match in _ISSUE_URL.finditer(body):
        add(match.start(), match.group(1), int(match.group(2)))
        used.append((match.start(), match.end()))
    for match in _REPO_HASH.finditer(body):
        if any(start <= match.start() < end for start, end in used):
            continue
        add(match.start(), match.group(1), int(match.group(2)))
        used.append((match.start(), match.end()))
    for match in _BARE.finditer(body):
        if any(start <= match.start() < end for start, end in used):
            continue
        before = body[max(0, match.start() - 12):match.start()]
        if _PR_PREFIX.search(before):
            continue
        add(match.start(), repo_default, int(match.group(1)))
    found.sort(key=lambda row: row[0])
    return [(repo, number) for _pos, repo, number in found]


def part_of_refs(body: str, default_repo: str = "", *, own: int = 0) -> List[Item]:
    """The open tracking issue an item says it is ``Part of`` (#1071)."""
    out: List[Item] = []
    for match in _PART_OF.finditer(str(body or "")):
        token = str(match.group(1) or "").strip().rstrip(".,;:")
        for ref in extract_refs(token, default_repo, own=own):
            if ref not in out:
                out.append(ref)
    return out


def depends_on(body: str, default_repo: str = "", *, own: int = 0
               ) -> Tuple[List[Item], str]:
    """``(refs, error)`` for an item's ``Depends on:`` line(s) (#1071).

    A line that names no readable GitHub item is reported as an error rather than treated
    as "no dependencies"; the caller tells the coordinator and does not block silently.
    """
    text = str(body or "")
    matches = list(_DEPENDS_LINE.finditer(text))
    if not matches:
        return [], ""
    refs: List[Item] = []
    errors: List[str] = []
    for match in matches:
        value = str(match.group(1) or "").strip()
        if _NONE_VALUE.fullmatch(value or ""):
            continue                               # explicit "none": no dependencies
        parsed = extract_refs(value, default_repo, own=own)
        if not value:
            errors.append("Depends on: names no issue")
        elif not parsed:
            errors.append(f"could not read Depends on: {value[:100]}")
        for ref in parsed:
            if ref not in refs:
                refs.append(ref)
    return refs, "; ".join(errors)


def task_refs(body: str, own: int = 0) -> List[int]:
    """Item numbers a tracking issue lists as its tasks (#1071)."""
    from swarmly.github.watch import tracking_item_refs
    try:
        return [int(n) for n in tracking_item_refs(str(body or ""), int(own or 0))]
    except Exception:                              # noqa: BLE001 - unreadable body lists none
        return []


def is_tracking_body(body: str, own: int = 0) -> bool:
    """Whether *body* carries a task list with at least one item ref (#1071)."""
    text = str(body or "")
    for chunk in _CHECKBOX_LINE.findall(text):
        if extract_refs(chunk, "", own=own) or re.search(r"(?<![\w/])#\d+\b", chunk):
            return True
    return False


def cycle_path(start: Item, deps_of: Callable[[Item], Sequence[Item]]) -> List[Item]:
    """A dependency cycle from *start* (``[start, ..., start]``), else [] (#1071)."""
    stack: List[Item] = []
    seen_ok: set = set()

    def walk(item: Item) -> List[Item]:
        if item in stack:
            return stack[stack.index(item):] + [item]
        if item in seen_ok:
            return []
        stack.append(item)
        try:
            for dep in deps_of(item) or ():
                found = walk(dep)
                if found:
                    return found
        finally:
            stack.pop()
        seen_ok.add(item)
        return []

    return walk(start)


def format_item(item: Item) -> str:
    return f"{item[0]}#{int(item[1])}"
