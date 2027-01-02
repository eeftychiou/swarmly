"""Topic archive control lines and defaults (#1021).

The home coordinator archives a topic with a reply line ``ARCHIVE: <topic id> — <reason>``
(or a bare ``ARCHIVE: <topic id>``, which takes :data:`DEFAULT_ARCHIVE_REASON`) and restores
one with ``RESTORE: <topic id>``. The parsing is pure here, like the ROUTE lines in
:mod:`home_coordinator`; the channel validates and applies every line again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Tuple

#: The reason a bare ``ARCHIVE: <topic id>`` line records (#1152).
DEFAULT_ARCHIVE_REASON = "finished (coordinator)"
#: Proposed defaults (the admin may change both on the project record).
DEFAULT_CLOSED_HOURS = 24.0
DEFAULT_INACTIVE_DAYS = 7.0
#: Legacy/loose bound for the stored one-line reason.
MAX_HOURS = 24.0 * 365 * 5
MAX_DAYS = 365.0 * 5

_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_SEP = r"(?:—|–|--|-|\||:)?"
_ARCHIVE = re.compile(
    r"^[ \t]*ARCHIVE:[ \t]*#?(\d+)(?:[ \t]*" + _SEP + r"[ \t]*(.*?))?[ \t]*$",
    re.M | re.I)
_RESTORE = re.compile(
    r"^[ \t]*RESTORE:[ \t]*#?(\d+)(?:[ \t]*" + _SEP + r"[ \t]*(.*?))?[ \t]*$",
    re.M | re.I)


@dataclass(frozen=True)
class ArchiveLine:
    """One ``ARCHIVE: <topic id> — <reason>`` line."""

    topic_id: int
    reason: str = ""


@dataclass(frozen=True)
class RestoreLine:
    """One ``RESTORE: <topic id> [— reason]`` line."""

    topic_id: int
    reason: str = ""


def _without_fences(text: str) -> str:
    return _FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text or "")


def parse_archive_lines_with_refusals(text: str
                                      ) -> Tuple[List[ArchiveLine], List[Tuple[str, str]]]:
    """The valid ``ARCHIVE:`` lines outside code fences, and the malformed ones."""
    from swarmly.state.records import clean_reason
    body = _without_fences(text)
    out: List[ArchiveLine] = []
    refused: List[Tuple[str, str]] = []
    for match in _ARCHIVE.finditer(body):
        raw = " ".join(match.group(0).split())
        try:
            tid = int(match.group(1))
        except (TypeError, ValueError):
            refused.append((raw, "malformed ARCHIVE line"))
            continue
        if tid <= 0:
            refused.append((raw, "malformed ARCHIVE line"))
            continue
        reason = clean_reason(match.group(2) or "") or DEFAULT_ARCHIVE_REASON
        out.append(ArchiveLine(tid, reason))
    return out, refused


def parse_archive_lines(text: str) -> List[ArchiveLine]:
    return parse_archive_lines_with_refusals(text)[0]


def parse_restore_lines_with_refusals(text: str
                                      ) -> Tuple[List[RestoreLine], List[Tuple[str, str]]]:
    from swarmly.state.records import clean_reason
    body = _without_fences(text)
    out: List[RestoreLine] = []
    refused: List[Tuple[str, str]] = []
    for match in _RESTORE.finditer(body):
        raw = " ".join(match.group(0).split())
        try:
            tid = int(match.group(1))
        except (TypeError, ValueError):
            refused.append((raw, "malformed RESTORE line"))
            continue
        if tid <= 0:
            refused.append((raw, "malformed RESTORE line"))
            continue
        out.append(RestoreLine(tid, clean_reason(match.group(2) or "")))
    return out, refused


def parse_restore_lines(text: str) -> List[RestoreLine]:
    return parse_restore_lines_with_refusals(text)[0]


def _strip_lines(text: str, pattern: re.Pattern) -> str:
    body = str(text or "")
    out: List[str] = []
    fenced = False
    for line in body.splitlines(keepends=True):
        if line.strip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if not fenced and pattern.match(line):
            continue
        out.append(line)
    return "".join(out).strip()


def strip_archive_lines(text: str) -> str:
    """*text* without its ``ARCHIVE:`` lines (outside fences)."""
    return _strip_lines(text, re.compile(r"^[ \t]*ARCHIVE:", re.I))


def strip_restore_lines(text: str) -> str:
    """*text* without its ``RESTORE:`` lines (outside fences)."""
    return _strip_lines(text, re.compile(r"^[ \t]*RESTORE:", re.I))
