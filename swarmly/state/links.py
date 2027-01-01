"""Work items and links (topic registry, phase 5): what a reference points to, and the lines
and commands that change a topic's links (``docs/design/topic-registry.md`` §1a, Link).

A link is a pointer to wherever the work lives -- GitHub, GitLab, Google Drive or another
cloud, a local path, or nothing at all (``provider: topic``: the topic is its own work item).
:func:`parse_ref` turns what a person or the coordinator writes into the link's fields.

The coordinator changes a topic's links with lines in its replies, recorded by the transport:

* ``LINK: <ref> [as work|reference|tracking] [in <topic id>] [— title]``
* ``ASSIGN: @bot <ref|L1> as <role> [effort <level>] [in <topic id>]``
* ``UNASSIGN: @bot <ref|L1> [as <role>] [in <topic id>]``
* ``PHASE: <ref|L1> <phase> [in <topic id>] [— <reason>]``
* ``UNLINK: <ref|L1> [in <topic id>]``
* ``SUBJECT: <one short sentence>``

The optional ``in <topic id>`` names another work topic: the home coordinator (#1138) uses
it to control any work topic of its project from home. Outside home only the current topic
may be named. The admin does the same with ``/link @bot``, ``/unlink @bot``,
``/phase <ref> <phase>`` and ``/topic subject <one short sentence>``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from swarmly.state.records import EFFORTS, LINK_ROLES, PHASES, clean_reason

_GH = re.compile(r"^https?://github\.com/([^/\s]+/[^/\s]+)/(issues|pull)/(\d+)\b", re.I)
_GL = re.compile(r"^https?://[^/\s]*gitlab[^/\s]*/(.+?)/-/(issues|merge_requests)/(\d+)\b", re.I)
_DRIVE = re.compile(r"^https?://(drive|docs)\.google\.com/", re.I)
_URL = re.compile(r"^https?://\S+$", re.I)
_SHORT = re.compile(r"^(?:([\w.-]+/[\w.-]+))?#(\d+)$")
_TASK = re.compile(r"^T-\d+-\d+$")
_LOCAL = re.compile(r"^(?:[A-Za-z]:[\\/]|/|\./|\.\./|~/)")


@dataclass(frozen=True)
class Ref:
    provider: str
    kind: str
    ref: str
    title: str = ""


def parse_ref(text: str, *, repo: Optional[str] = None) -> Optional[Ref]:
    """What ``text`` points to, or None. ``repo`` (owner/name) resolves a bare ``#12``."""
    token = str(text or "").strip().strip("<>").rstrip(".,;)")
    if not token:
        return None
    found = _GH.match(token)
    if found:
        kind = "pr" if found.group(2).lower() == "pull" else "issue"
        number = found.group(3)
        return Ref("github", kind, f"https://github.com/{found.group(1)}/"
                                   f"{'pull' if kind == 'pr' else 'issues'}/{number}",
                   f"#{number}")
    found = _GL.match(token)
    if found:
        kind = "pr" if found.group(2).lower() == "merge_requests" else "issue"
        return Ref("gitlab", kind, token.split("#")[0], f"!{found.group(3)}"
                   if kind == "pr" else f"#{found.group(3)}")
    found = _SHORT.match(token)
    if found:
        owner = found.group(1) or repo
        if not owner:
            return None
        return Ref("github", "issue", f"https://github.com/{owner}/issues/{found.group(2)}",
                   f"#{found.group(2)}")
    if _DRIVE.match(token):
        kind = "folder" if "/folders/" in token else "doc"
        return Ref("gdrive", kind, token)
    if _URL.match(token):
        return Ref("cloud", "doc", token)
    if _TASK.match(token):
        return Ref("topic", "task", token)
    if _LOCAL.match(token):
        kind = "folder" if token.endswith(("/", "\\")) else "file"
        return Ref("local", kind, token)
    return None


# -- lines in the coordinator's replies --------------------------------------------------

@dataclass(frozen=True)
class LinkLine:
    ref: str
    role: str = "work"
    title: str = ""
    #: #1138: the work topic to act on from home (0 = the topic the line is written in).
    target: int = 0


@dataclass(frozen=True)
class AssignLine:
    agent: str
    ref: str
    role: str
    #: #1070: an optional reasoning effort for a developer assignment (empty = none).
    effort: str = ""
    #: #1138: the work topic to act on from home (0 = the current topic).
    target: int = 0


@dataclass(frozen=True)
class UnassignLine:
    """#1138: ``UNASSIGN: @bot <ref|L1> [as <role>] [in <topic id>]``."""

    agent: str
    ref: str
    role: str = ""
    target: int = 0


@dataclass(frozen=True)
class PhaseLine:
    ref: str
    phase: str
    #: The one-line reason a ``blocked`` phase gives (stored on the work link as
    #: ``blocked_on``), or the explicit designer on a ``design`` phase
    #: (``designer @<alias>``, stored on the work link as ``designer``).
    reason: str = ""
    #: #1138: the work topic to act on from home (0 = the current topic).
    target: int = 0


@dataclass(frozen=True)
class UnlinkLine:
    """#1138: ``UNLINK: <ref|L1> [in <topic id>]`` removes a link from the topic."""

    ref: str
    target: int = 0


#: A topic's main subject is one short sentence (#1019).
SUBJECT_CAP = 240


@dataclass(frozen=True)
class SubjectLine:
    text: str


def clean_subject(value: object, limit: int = SUBJECT_CAP) -> str:
    """One short subject sentence: collapsed whitespace, no leading ``#N`` item number."""
    text = " ".join(str(value or "").split())
    text = re.sub(r"^#\d+[ \t]*[—–:-]*[ \t]*", "", text)
    if limit > 0 and len(text) > limit:
        text = text[:max(0, limit - 1)].rstrip() + "…"
    return text


# Upper case only, one line each ([ \t], never \s, which would run into the next line): a
# reply that says "Link: <url>" in passing, or a bullet after a LINK line, is prose.
_TARGET = r"(?:[ \t]+in[ \t]+#?([1-9]\d*))?"
_LINK_LINE = re.compile(r"^[ \t]*LINK:[ \t]*(\S+)(?:[ \t]+as[ \t]+(\w+))?"
                        + _TARGET +
                        r"(?:[ \t]*[—–-]+[ \t]*([^\n]+?))?[ \t]*$", re.M)
_ASSIGN_LINE = re.compile(
    r"^[ \t]*ASSIGN:[ \t]*@?([\w.-]+[^\s<>]*)[ \t]+(\S+)[ \t]+as[ \t]+([\w-]+)"
    r"(?:[ \t]+effort[ \t]+([\w-]+))?"
    + _TARGET + r"[ \t]*$", re.M)
_ASSIGN_EFFORTS = tuple(level for level in EFFORTS if level != "default")
_UNASSIGN_LINE = re.compile(
    r"^[ \t]*UNASSIGN:[ \t]*@?([\w.-]+[^\s<>]*)[ \t]+(\S+)"
    r"(?:[ \t]+as[ \t]+([\w-]+))?" + _TARGET + r"[ \t]*$", re.M)
_PHASE_LINE = re.compile(r"^[ \t]*PHASE:[ \t]*(\S+)[ \t]+(\w+)"
                         + _TARGET + r"(?:[ \t]+(.*?))?[ \t]*$", re.M)
_UNLINK_LINE = re.compile(r"^[ \t]*UNLINK:[ \t]*(\S+)" + _TARGET + r"[ \t]*$", re.M)
_SUBJECT_LINE = re.compile(r"^[ \t]*SUBJECT:[ \t]*(.*?)[ \t]*$", re.M)
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)


def describe_line(line: object) -> str:
    """A registry line as it was written in a reply, for a refusal log or notice."""
    if isinstance(line, LinkLine):
        text = f"LINK: {line.ref}"
        if line.role != "work":
            text += f" as {line.role}"
        if getattr(line, "target", 0):
            text += f" in {line.target}"
        if line.title:
            text += f" — {line.title}"
        return text
    if isinstance(line, AssignLine):
        text = f"ASSIGN: @{str(line.agent).lstrip('@')} {line.ref} as {line.role}"
        effort = str(getattr(line, "effort", "") or "").strip().lower()
        if effort:
            text += f" effort {effort}"
        if getattr(line, "target", 0):
            text += f" in {line.target}"
        return text
    if isinstance(line, UnassignLine):
        text = f"UNASSIGN: @{str(line.agent).lstrip('@')} {line.ref}"
        if line.role:
            text += f" as {line.role}"
        if getattr(line, "target", 0):
            text += f" in {line.target}"
        return text
    if isinstance(line, PhaseLine):
        text = f"PHASE: {line.ref} {line.phase}"
        if getattr(line, "target", 0):
            text += f" in {line.target}"
        return f"{text} — {line.reason}" if line.reason else text
    if isinstance(line, UnlinkLine):
        text = f"UNLINK: {line.ref}"
        return f"{text} in {line.target}" if getattr(line, "target", 0) else text
    if isinstance(line, SubjectLine):
        return f"SUBJECT: {line.text}"
    return str(line)


_LINK_SYNTAX = ("LINK: <ref> [as work|tracking|reference] [in <topic id>] [— title]")
_ASSIGN_SYNTAX = ("ASSIGN: @<bot> <ref|L1> as <role> [effort <level>] [in <topic id>]")
_UNASSIGN_SYNTAX = "UNASSIGN: @<bot> <ref|L1> [as <role>] [in <topic id>]"
_PHASE_SYNTAX = "PHASE: <ref|L1> <phase> [in <topic id>]"
_UNLINK_SYNTAX = "UNLINK: <ref|L1> [in <topic id>]"
_SUBJECT_SYNTAX = "SUBJECT: <one short sentence>"


def parse_lines_with_refusals(text: str) -> Tuple[List[object], List[Tuple[str, str]]]:
    """The LINK/ASSIGN/PHASE lines of a reply, and the control lines refused as malformed.

    Anything in a fenced code block (an example the bot is explaining) is skipped silently.
    A line that starts as a control line but names an unknown link role or phase, or does
    not match the line syntax, is returned as ``(line, reason)`` so the caller can report it
    back instead of dropping it quietly (#719)."""
    cleaned = _FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text or "")
    lines: List[object] = []
    refused: List[Tuple[str, str]] = []
    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("LINK:"):
            match = _LINK_LINE.match(line)
            if match is None or match.end() != len(line):
                refused.append((line, f"malformed {_LINK_SYNTAX}"))
                continue
            role = (match.group(2) or "work").lower()
            if role not in LINK_ROLES:
                refused.append((line, f"unknown link role {role!r}; expected one of: "
                                      f"{', '.join(LINK_ROLES)}"))
                continue
            lines.append(LinkLine(match.group(1), role, (match.group(4) or "").strip(),
                                  int(match.group(3) or 0)))
        elif line.startswith("ASSIGN:"):
            match = _ASSIGN_LINE.match(line)
            if match is None or match.end() != len(line):
                refused.append((line, f"malformed {_ASSIGN_SYNTAX}"))
                continue
            role = match.group(3).lower()
            effort = str(match.group(4) or "").strip().lower()
            if effort and effort not in _ASSIGN_EFFORTS:
                refused.append((line, f"unknown effort {effort!r}; expected one of: "
                                      f"{', '.join(_ASSIGN_EFFORTS)}"))
                continue
            if effort and role != "developer":
                refused.append((line, "effort applies only to a developer assignment"))
                continue
            lines.append(AssignLine(match.group(1), match.group(2), role, effort,
                                    int(match.group(5) or 0)))
        elif line.startswith("UNASSIGN:"):
            match = _UNASSIGN_LINE.match(line)
            if match is None or match.end() != len(line):
                refused.append((line, f"malformed {_UNASSIGN_SYNTAX}"))
                continue
            role = (match.group(3) or "").strip().lower()
            lines.append(UnassignLine(match.group(1), match.group(2), role,
                                      int(match.group(4) or 0)))
        elif line.startswith("PHASE:"):
            match = _PHASE_LINE.match(line)
            if match is None or match.end() != len(line):
                refused.append((line, f"malformed {_PHASE_SYNTAX}"))
                continue
            phase = match.group(2).lower()
            if phase not in PHASES:
                refused.append((line, f"unknown phase {phase!r}; expected one of: "
                                      f"{', '.join(PHASES)}"))
                continue
            rest = (match.group(4) or "").strip()
            target = int(match.group(3) or 0)
            if not target and re.match(r"^in(?:\s|$)", rest, re.I):
                refused.append((line, f"malformed {_PHASE_SYNTAX}"))
                continue
            reason = ""
            if rest:
                if phase not in ("blocked", "design"):
                    refused.append((line, f"malformed {_PHASE_SYNTAX}"))
                    continue
                reason = clean_reason(re.sub(r"^[\u2014\u2013:-]+\s*", "", rest))
            lines.append(PhaseLine(match.group(1), phase, reason, target))
        elif line.startswith("UNLINK:"):
            match = _UNLINK_LINE.match(line)
            if match is None or match.end() != len(line):
                refused.append((line, f"malformed {_UNLINK_SYNTAX}"))
                continue
            lines.append(UnlinkLine(match.group(1), int(match.group(2) or 0)))
        elif line.startswith("SUBJECT:"):
            match = _SUBJECT_LINE.match(line)
            if match is None or match.end() != len(line):
                refused.append((line, f"malformed {_SUBJECT_SYNTAX}"))
                continue
            subject = clean_subject(match.group(1))
            if not subject:
                refused.append((line, f"malformed {_SUBJECT_SYNTAX}"))
                continue
            if len(subject) > SUBJECT_CAP:
                refused.append((line, f"subject is longer than {SUBJECT_CAP} characters"))
                continue
            lines.append(SubjectLine(subject))
    return lines, refused


def parse_lines(text: str) -> List[object]:
    """The LINK/ASSIGN/PHASE lines of a reply, in order. Malformed ones are skipped, and so
    is anything in a fenced code block (an example the bot is explaining)."""
    return parse_lines_with_refusals(text)[0]

def strip_subject_lines(text: str) -> str:
    """*text* without its upper-case ``SUBJECT:`` lines (outside fences)."""
    body = str(text or "")
    out: List[str] = []
    fenced = False
    for line in body.splitlines(keepends=True):
        if line.strip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if not fenced and re.match(r"^[ \t]*SUBJECT:", line):
            continue
        out.append(line)
    return "".join(out).strip()
