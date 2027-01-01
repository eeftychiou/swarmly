"""GitHub notifications backstop watcher.

Polls GitHub notifications for configured projects, deduplicates via state file,
skips items already mentioned/handled in the bound topic, and queues turns for missed pings.

It also carries the CI wake (issue #24): a pull request an agent is waiting on has its check
runs polled here, and when they reach a terminal state the waiting agent gets one turn with
the result — once per head commit, across restarts.
"""

from __future__ import annotations

import dataclasses
import datetime
import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TYPE_CHECKING

from swarmly.github.client import (GitHubClient, GitHubError, IssueClose, Notification,
                                  PRChecks)
from swarmly.telegram.adapters.base import IncomingMessage
from swarmly.telegram.config import AgentConfig, ProjectSettings
from swarmly.telegram.merge_gate import is_docs_only
from swarmly.telegram.projects import (ProjectRouter, project_fallback_topic,
                                       project_home_topic, project_members,
                                       project_placement_guard)
from swarmly.github.monitor_text import fenced_excerpt, fenced_titles, safe_title
from swarmly.telegram.redact import Redactor

if TYPE_CHECKING:
    from swarmly.telegram.channel import AgentChannel

logger = logging.getLogger("swarmly.github.watch")

#: Reasons addressed to the agent itself, or on its own issue or pull request (author: new
#: review comments on its PR). Only these fire again on new activity; a thread the agent
#: merely commented on or follows (comment, subscribed, ci_activity, ...) fires once, so two
#: agents commenting on one issue cannot wake each other forever.
REFIRE_REASONS = frozenset({"mention", "team_mention", "review_requested", "assign",
                            "author"})

#: Issue #87: the notification reasons and subject types that are a **bot's own machinery**
#: talking -- a CI run, a workflow. They feed the CI watches (#24) and the round state (#86),
#: and never become a chat reply addressed to "@GitHub": the swarm asking itself, in public,
#: what its own runner just did.
CI_REASONS = frozenset({"ci_activity", "workflow_run"})
CI_SUBJECTS = frozenset({"CheckSuite", "WorkflowRun", "CheckRun"})

#: Notification reasons a new comment can produce on a thread (#875). Only these use the
#: comment fingerprint to de-duplicate a notification against direct comment polling; a
#: review request or assignment on the same thread is a different event and still fires.
COMMENT_REASONS = frozenset({"comment", "mention", "team_mention", "author"})

#: #943 review: most queued comment events one digest turn carries; the rest stays queued
#: for the next free comment-turn slot, so one hostile burst cannot become one huge prompt.
COMMENT_DIGEST_MAX = 20


def comment_fingerprint(repo: str, number: Optional[int], author: str,
                        created_at: str, body: str) -> str:
    """A stable identity for a comment seen through two paths (#875).

    Direct polling knows GitHub's numeric comment id; a notification only carries the
    thread's last comment as ``issue_view``/``pr_view`` returned it. The fingerprint over
    repo#number, author, created time and body lets both paths recognise the same event.
    """
    if number is None:
        return ""
    who = str(author or "").strip().lstrip("@").lower()
    digest = hashlib.sha1(str(body or "").encode("utf-8", "replace")).hexdigest()[:16]
    return f"{str(repo or '').lower()}#{int(number)}|{who}|{str(created_at or '').strip()}|{digest}"


#: A turn that failed leaves its notification unread, so the next poll picks it up again --
#: without turning one broken turn into a hot loop. Between attempts the thread waits
#: ``poll_minutes * 2**(attempt - 1)`` (one poll interval, then two, then four), and after
#: this many failures it is given up **loudly**: an error in the poll outcome, the
#: notification marked read so it stops absorbing the repo's poll, and a log line. Bounded
#: retries were chosen over an unbounded retry because a permanently failing turn (a broken
#: checkout, an expired token) would otherwise never let the poll move past that thread.
MAX_TURN_ATTEMPTS = 3


def _utc(now: Optional[float] = None) -> str:
    moment = (
        datetime.datetime.now(datetime.timezone.utc)
        if now is None
        else datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    )
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


#: A task-list line in a tracking issue body: ``- [ ] #65`` / ``- [x] #68``. Group 1 is the
#: mark (blank = unticked), group 2 the item text.
_CHECKBOX_LINE = re.compile(r"^\s*[-*]\s*\[([ xX])\]\s*(.*)$", re.M)
#: "no close details supplied": _item_states reads them for a closed parent (#910 item 4).
_NO_CLOSE = object()
_ISSUE_REF = re.compile(r"#(\d+)")
#: An item marked moved to its own issue (#910): ``moved to #639 (own issue)``. It is no
#: longer this parent's slice, so it stops counting in both readings of the item list.
_MOVED_ITEM = re.compile(r"\bmoved\s+to\s+(?:its\s+own\s+issue\s+)?#(\d+)\b", re.I)
#: A reference token in a listing or a reference parenthesis (#1119): ``#65`` or
#: ``PR #1126``. Every ref in a list may carry the prefix.
_REF_TOKEN = re.compile(
    r"(?:(?:issue|pr|pull\s+request|slice|work)\s*)?#(\d+)\b", re.I)
#: One separator between slice refs in a list: comma, semicolon, slash, ``&``, ``+``, or
#: ``and`` (``, and`` is two separators applied in sequence).
_LIST_SEP_TOKEN = re.compile(r"[,;/&+]|\band\b", re.I)
_EMPHASIS = re.compile(r"[*_~`]+")
#: Label forms before a slice ref: ``S1: #A``, ``**S1**: #A``, ``Slice 1 — fence …: #A``.
_LABEL_PREFIX = re.compile(
    r"^\s*(?:\*\*|__)?(?:[A-Za-z][\w.-]*(?:\s+[\w-]+)?)[^:\n#]{0,80}?"
    r"(?:\*\*|__)?\s*:\s*(?:\*\*|__)?", re.I)
#: The compact slice label: ``Slice 1, #900`` / ``Slice 1 — #900``.
_LABEL_SLICE_PREFIX = re.compile(
    r"^\s*(?:\*\*|__)?(?:slice|step)\s+[\w-]+\s*[,:—–-]+\s*(?:\*\*|__)?", re.I)
#: A reference parenthesis: its leading refs are slices (#1119) — ``(#A)``,
#: ``(issue #A)``, ``(#A, PR #B @sha)``. Prose in parentheses ("notes from #A") has no
#: leading ref and names no slice.
_PAREN_GROUP = re.compile(r"\(([^()]*)\)")


def moved_item_refs(body: str, own: int) -> List[int]:
    """The destination ``#N`` of each item marked ``moved to #N`` in *body* (#910)."""
    refs: List[int] = []
    for line in (body or "").splitlines():
        for match in _MOVED_ITEM.finditer(line):
            number = int(match.group(1))
            if number != int(own) and number not in refs:
                refs.append(number)
    return refs


def _active_refs(chunk: str, own: int) -> List[int]:
    """Refs in *chunk* minus each item marked ``moved to #N`` and its destination (#910).

    Only the item immediately before ``moved to`` is dropped, so a shared line
    ``- [ ] #65, #68 — moved to #69`` keeps #65 while #68 and #69 do not count.
    """
    refs: List[int] = []

    def add(found: List[int]) -> None:
        for number in found:
            if number != int(own) and number not in refs:
                refs.append(number)

    def numbers(text: str) -> List[int]:
        out: List[int] = []
        for match in _ISSUE_REF.finditer(text):
            number = int(match.group(1))
            if number not in out:
                out.append(number)
        return out

    pos = 0
    for moved in _MOVED_ITEM.finditer(chunk):
        before = numbers(chunk[pos:moved.start()])
        if before:
            before.pop()                       # the item just before "moved to" moved away
        add(before)
        pos = moved.end()
    add(numbers(chunk[pos:]))
    return refs


def _matching_paren(text: str, start: int) -> Optional[int]:
    """The index of the ``)`` closing the ``(`` at *start*, or None when unclosed."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _next_separator(text: str, pos: int) -> Optional[Tuple[int, int]]:
    """The next list separator at or after *pos*, skipping parenthetical annotations.

    Returns ``(start, end)`` of the separator, or None. Parentheses are skipped whole so a
    comma or the word "and" inside an annotation does not split the ref list.
    """
    index = pos
    while index < len(text):
        if text[index] == "(":
            close = _matching_paren(text, index)
            if close is None:
                return None
            index = close + 1
            continue
        match = _LIST_SEP_TOKEN.match(text, index)
        if match:
            return match.start(), match.end()
        index += 1
    return None


def _skip_separators(text: str, pos: int) -> Optional[int]:
    """Skip whitespace and one or more list separators (``, and`` counts as two)."""
    seen = False
    index = pos
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        match = _LIST_SEP_TOKEN.match(text, index)
        if not match:
            break
        index = match.end()
        seen = True
    return index if seen else None


def _skip_annotations(text: str, pos: int) -> int:
    """Skip whitespace, emphasis and balanced parenthetical annotations from *pos*."""
    index = pos
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        emphasis = _EMPHASIS.match(text, index)
        if emphasis:
            index = emphasis.end()
            continue
        if text[index] == "(":
            close = _matching_paren(text, index)
            if close is None:
                break
            index = close + 1
            continue
        break
    return index


def _leading_refs(text: str, own: int) -> List[Tuple[int, int]]:
    """``(position, number)`` for a leading reference list (#1119).

    Reads refs separated by ``,``, ``;``, ``/``, ``&``, ``+`` or ``and`` (``, and`` allowed),
    with annotations between them (``#65 (docs) and #68 (tests)``, ``#65 docs, #68 tests``),
    and stops at the first text that is not a separator or a ref -- so a sentence after the
    refs ("#65 — follow-up of #593") keeps its mention out of the slices.
    """
    own = int(own)
    found: List[Tuple[int, int]] = []

    def add(pos: int, number: int) -> None:
        if number != own and number not in [n for _, n in found]:
            found.append((pos, number))

    pos = _skip_annotations(text, 0)
    match = _REF_TOKEN.match(text, pos)
    if not match:
        return found
    while True:
        add(match.start(), int(match.group(1)))
        pos = _skip_annotations(text, match.end())
        nxt: Optional[int] = None
        if _REF_TOKEN.match(text, pos):
            nxt = pos                           # bare space-separated refs: "#65 #68"
        else:
            separator = _next_separator(text, pos)
            if separator is not None:
                after = _skip_separators(text, separator[0])
                if after is not None:
                    after = _skip_annotations(text, after)
                    if _REF_TOKEN.match(text, after):
                        nxt = after
        if nxt is None:
            break
        match = _REF_TOKEN.match(text, nxt)
        if not match:
            break
    return found


def _slice_ref_positions(content: str, own: int) -> List[Tuple[int, int]]:
    """``(position, number)`` for the refs a checklist line states as its slice (#1119).

    A number stands for the item when it leads the item text (``#A title``, ``#A, #B``),
    follows the item label (``S1: #A title``, ``Slice 1 — …: #A``), or opens a reference
    parenthesis anywhere after it (``S1: title (#A, PR #B @sha) — notes``). A number inside
    a sentence ("notes from #A") is a mention and names no slice.
    """
    own = int(own)
    found: List[Tuple[int, int]] = []

    def add(pos: int, number: int) -> None:
        if number != own and number not in [n for _, n in found]:
            found.append((pos, number))

    # Leading refs.
    for pos, number in _leading_refs(content, own):
        add(pos, number)
    # Refs right after an item label: "S1: #A title", "Slice 1 — fence …: #A".
    for prefix in (_LABEL_PREFIX, _LABEL_SLICE_PREFIX):
        match = prefix.match(content)
        if not match:
            continue
        rest = content[match.end():]
        if not _REF_TOKEN.match(rest, _skip_annotations(rest, 0)):
            continue
        base = match.end()
        for pos, number in _leading_refs(rest, own):
            add(base + pos, number)
    # Reference parentheses anywhere on the line: "(#A, PR #B @sha)".
    for group in _PAREN_GROUP.finditer(content):
        base = group.start(1)
        for pos, number in _leading_refs(group.group(1), own):
            add(base + pos, number)
    return found


def _line_slice_refs(content: str, own: int) -> Tuple[List[int], List[int]]:
    """``(active, stated)`` slice refs on one checklist line, moved items excluded.

    ``stated`` still names the slice before moved-away items are dropped, so a moved-only
    line still counts as one that states its slice (#910, #1119) -- including a line whose
    only slice is ``moved to #N``.
    """
    positions = _slice_ref_positions(content, own)
    active = list(positions)
    moved = list(_MOVED_ITEM.finditer(content))
    for moved_item in moved:
        destination = int(moved_item.group(1))
        active = [(pos, number) for pos, number in active if number != destination]
        before = [pair for pair in active if pair[0] < moved_item.start()]
        if before:
            active.remove(before[-1])
    stated = [number for _, number in positions]
    if not stated and moved:
        stated = [int(item.group(1)) for item in moved]
    return [number for _, number in active], stated


def unticked_unlisted_lines(body: str, own: int) -> List[str]:
    """Unticked checklist lines that name no slice as their item (#1119).

    Such a line is work the body still states as open, but GitHub knows no slice number to
    check for it, so a parent with one stays open. A line marked ``moved to #N`` names its
    slice (#910) and does not block.
    """
    lines: List[str] = []
    for mark, content in _CHECKBOX_LINE.findall(body or ""):
        if mark.strip():
            continue
        _active, stated = _line_slice_refs(content, int(own))
        if stated:
            continue
        text = content.strip() or "(empty item)"
        if text not in lines:
            lines.append(text)
    return lines


def tracking_item_refs(body: str, own: int) -> List[int]:
    """The issues and PRs a tracking issue lists as its items (issue #65).

    The checklist is the list when the body has one -- a ticked box is not proof, the state
    of the item it names decides -- and otherwise every ``#N`` in the body counts. The
    tracking issue's own number never does. An item marked ``moved to #N`` (#910) is no
    longer this parent's slice and does not count.

    This is the **broad** reading, for refusing a close: `#189` mentions eight issues in prose
    and every one of them may be checked. A close nobody asked for is recoverable ("reopen
    it"); :func:`listed_item_refs` is the narrow one that closing needs.
    """
    text = body or ""
    boxes = [content for _mark, content in _CHECKBOX_LINE.findall(text)]
    chunks = boxes if boxes else text.splitlines()
    refs: List[int] = []
    for chunk in chunks:
        for number in _active_refs(chunk, own):
            if number not in refs:
                refs.append(number)
    return refs


#: A line that *states* its slices rather than mentioning them: ``split into #65, #68``,
#: ``slices: #65 #68``, ``sub-issues - #65``. The phrase leads the line, so prose that merely
#: mentions a number ("#117 stayed open after all its slices (#133…) merged", from #189's own
#: body) is a mention, not a listing.
_LISTED_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:"
    r"split\s+(?:in)?to\s+|split\s+as\s+"                       # "split into #65, #68"
    r"|(?:slices?|sub-?issues?|children|parts)\s*(?:[:=\-—]\s*|of\s+)"   # "slices: #65"
    r")", re.I)


def listed_item_refs(body: str, own: int) -> Tuple[List[int], bool]:
    """``(refs, listed)`` — the slices a parent names, and whether it names them at all.

    #227 item 2 closes a parent that is **finished**, so it may only act on a body that
    states its slices: a task-list line, or a line that opens with what the list is
    (``split into #a, #b``, ``slices: #a``). A body that only mentions numbers in prose lists
    nothing — closing on that reading is how #189 would have closed with #228 and #226 still
    open, which is the failure #227 exists to prevent, inverted.

    On a checklist line a number is a slice only where it stands for the item (``#A title``
    or ``S1: title (#A)``); a number in a sentence ("notes from #A") is a mention (#1119).
    Unticked lines with no slice are reported by :func:`unticked_unlisted_lines`, which the
    close also refuses on.
    """
    text = body or ""
    own = int(own)

    boxes = _CHECKBOX_LINE.findall(text)
    if boxes:
        listed = False
        refs: List[int] = []
        for _mark, chunk in boxes:
            active, stated = _line_slice_refs(chunk, own)
            if stated:
                listed = True
            for number in active:
                if number not in refs:
                    refs.append(number)
        return refs, listed
    lines = [line for line in text.splitlines() if _LISTED_LINE.match(line)]
    listed = False
    refs = []
    for line in lines:
        match = _LISTED_LINE.match(line)
        active, stated = _line_slice_refs(line[match.end():] if match else line, own)
        if stated:
            listed = True
        for number in active:
            if number not in refs:
                refs.append(number)
    return refs, listed


def item_blocker(state: Optional[str], *, is_pr: bool = False) -> Optional[str]:
    """Why an item's state blocks a round end, or None when it does not.

    Done is ``CLOSED`` for an issue but ``MERGED`` for a pull request: a PR that was closed
    without being merged is work that never landed, and it reads as ``CLOSED`` too -- which
    is why the kind has to be known here (review of PR #76). A state GitHub could not tell us
    is *not done*: refusing a report is recoverable, reporting a half-finished round is not.
    """
    word = (state or "").upper()
    if not word:
        return "unchecked"
    if word == "MERGED":
        return None
    if word == "CLOSED":
        return "closed, unmerged" if is_pr else None
    return "open" if word == "OPEN" else word.lower()


@dataclass
class NotificationState:
    """Tracks processed notification IDs and last poll timestamp."""

    processed_ids: Dict[str, str] = field(default_factory=dict)  # id -> timestamp
    last_poll: Optional[str] = None
    #: notification id -> {"attempts": n, "retry_after": ISO-8601 UTC}: a turn that failed.
    #: The notification stays unread and is retried after ``retry_after``, or given up once
    #: ``attempts`` reaches ``MAX_TURN_ATTEMPTS``.
    failures: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: repo -> the issue numbers last seen OPEN carrying ``github.tracking_label``. A number
    #: that leaves this set as CLOSED is a round that just ended (issue #25): closing is not
    #: a notification, so the poller has to remember what was open to notice it went away.
    tracking_open: Dict[str, List[int]] = field(default_factory=dict)
    #: "repo#number" -> the title of a tracking issue whose closure has not been reported
    #: yet. A failed report turn leaves the entry queued for a later poll instead of losing
    #: the round end.
    pending_reports: Dict[str, str] = field(default_factory=dict)
    #: "repo#number" -> when the round report was posted for that closure. An issue that
    #: stays closed wakes the coordinator once, not once per poll; reopening drops the entry
    #: so a second closure is a second round end.
    round_reports: Dict[str, str] = field(default_factory=dict)
    #: "repo#number" -> the item list of a tracking issue that was closed while some of its
    #: items were still open or unmerged (issue #65). Such a close is **not** a round end:
    #: the report is refused and the coordinator is told what is still open, once.
    blocked_closes: Dict[str, str] = field(default_factory=dict)
    #: "repo#number" -> when a refused close was reported. Stops a still-closed issue from
    #: re-announcing its refusal on every poll; a reopen clears it.
    blocked_reported: Dict[str, str] = field(default_factory=dict)
    #: "repo#number" -> "actor|reason" of a deliberate close (the swarm, the admin or
    #: ``not_planned``; #910). Kept apart from ``blocked_reported`` so a later reopen can tell
    #: a close the admin decided from one the coordinator was asked to reconsider.
    deliberate_closes: Dict[str, str] = field(default_factory=dict)
    #: "repo#number" -> when the transport posted its "every listed slice has landed" line on
    #: a parent (#227 review). A close that keeps failing (a locked issue, a token that lost
    #: `issues: write`) must not re-post the same comment on every poll: the note goes once,
    #: the close is retried silently.
    parent_notes: Dict[str, str] = field(default_factory=dict)
    #: "repo#number" -> the landed slice signature of a parent the transport closed itself
    #: (#1119). Kept after the parent is reopened: the transport must not close it again for
    #: the same landed slices, so its owed rows stay open.
    auto_closed_parents: Dict[str, str] = field(default_factory=dict)
    #: #827 / #531: per-project monitoring baseline marker (presence = baseline taken), the
    #: item tokens already seen, events waiting for the next allowed turn, and the timestamps
    #: of monitoring turns in the last hour for the cap.
    monitor_baseline: Dict[str, Any] = field(default_factory=dict)
    monitor_seen: Dict[str, List[str]] = field(default_factory=dict)
    monitor_pending: Dict[str, List[str]] = field(default_factory=dict)
    monitor_turns: Dict[str, List[float]] = field(default_factory=dict)
    #: #875: repo -> ISO-8601 GitHub update stamp of the newest issue/PR comment read.
    comment_cursors: Dict[str, str] = field(default_factory=dict)
    #: #875: comment id -> stamp: direct-polling de-dupe by event identity.
    processed_comments: Dict[str, str] = field(default_factory=dict)
    #: #875: comment fingerprint -> stamp: lets a notification and direct polling recognise
    #: the same human comment and deliver it once.
    comment_keys: Dict[str, str] = field(default_factory=dict)
    #: #943: per-project comment events waiting for the next allowed comment-turn slot,
    #: with the text and identity needed to deliver and acknowledge each one; never dropped.
    comment_pending: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    #: #943: per-project timestamps of comment-driven turns in the last hour, a bucket of
    #: its own separate from ``monitor_turns`` (the cap value itself is shared).
    comment_turns: Dict[str, List[float]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Optional[Path]) -> "NotificationState":
        if not path or not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return cls()
            raw_processed = data.get("processed_ids") or data.get("processed") or {}
            processed: Dict[str, str] = {}
            if isinstance(raw_processed, dict):
                processed = {str(k): str(v) for k, v in raw_processed.items()}
            elif isinstance(raw_processed, list):
                processed = {str(k): _utc() for k in raw_processed}
            failures: Dict[str, Dict[str, Any]] = {}
            raw_failures = data.get("failures")
            if isinstance(raw_failures, dict):
                for key, value in raw_failures.items():
                    if isinstance(value, dict):
                        try:
                            failures[str(key)] = {"attempts": int(value.get("attempts") or 0),
                                                  "retry_after": str(value.get("retry_after") or "")}
                        except (TypeError, ValueError):
                            continue
            tracking_open: Dict[str, List[int]] = {}
            raw_tracking = data.get("tracking_open")
            if isinstance(raw_tracking, dict):
                for repo, numbers in raw_tracking.items():
                    if not isinstance(numbers, list):
                        continue
                    kept: List[int] = []
                    for number in numbers:
                        try:
                            kept.append(int(number))
                        except (TypeError, ValueError):
                            continue
                    tracking_open[str(repo)] = kept
            round_reports: Dict[str, str] = {}
            raw_reports = data.get("round_reports")
            if isinstance(raw_reports, dict):
                round_reports = {str(k): str(v) for k, v in raw_reports.items()}
            pending_reports: Dict[str, str] = {}
            raw_pending = data.get("pending_reports")
            if isinstance(raw_pending, dict):
                pending_reports = {str(k): str(v) for k, v in raw_pending.items()}
            blocked_closes: Dict[str, str] = {}
            raw_blocked = data.get("blocked_closes")
            if isinstance(raw_blocked, dict):
                blocked_closes = {str(k): str(v) for k, v in raw_blocked.items()}
            blocked_reported: Dict[str, str] = {}
            raw_reported = data.get("blocked_reported")
            if isinstance(raw_reported, dict):
                blocked_reported = {str(k): str(v) for k, v in raw_reported.items()}
            deliberate_closes: Dict[str, str] = {}
            raw_deliberate = data.get("deliberate_closes")
            if isinstance(raw_deliberate, dict):
                deliberate_closes = {str(k): str(v) for k, v in raw_deliberate.items()}
            parent_notes: Dict[str, str] = {}
            raw_notes = data.get("parent_notes")
            if isinstance(raw_notes, dict):
                parent_notes = {str(k): str(v) for k, v in raw_notes.items()}
            monitor_baseline: Dict[str, Any] = {}
            raw_baseline = data.get("monitor_baseline")
            if isinstance(raw_baseline, dict):
                monitor_baseline = {str(k): dict(v) if isinstance(v, dict) else {}
                                    for k, v in raw_baseline.items()}
            monitor_seen: Dict[str, List[str]] = {}
            raw_seen = data.get("monitor_seen")
            if isinstance(raw_seen, dict):
                for k, values in raw_seen.items():
                    if isinstance(values, list):
                        monitor_seen[str(k)] = [str(v) for v in values]
            monitor_pending: Dict[str, List[str]] = {}
            raw_pending = data.get("monitor_pending")
            if isinstance(raw_pending, dict):
                for k, values in raw_pending.items():
                    if isinstance(values, list):
                        monitor_pending[str(k)] = [str(v) for v in values]
            monitor_turns: Dict[str, List[float]] = {}
            raw_turns = data.get("monitor_turns")
            if isinstance(raw_turns, dict):
                for k, values in raw_turns.items():
                    if isinstance(values, list):
                        kept_turns: List[float] = []
                        for v in values:
                            try:
                                kept_turns.append(float(v))
                            except (TypeError, ValueError):
                                continue
                        monitor_turns[str(k)] = kept_turns
            comment_pending: Dict[str, List[Dict[str, Any]]] = {}
            raw_comment_pending = data.get("comment_pending")
            if isinstance(raw_comment_pending, dict):
                for k, values in raw_comment_pending.items():
                    if isinstance(values, list):
                        comment_pending[str(k)] = [dict(v) for v in values
                                                   if isinstance(v, dict)]
            comment_turns: Dict[str, List[float]] = {}
            raw_comment_turns = data.get("comment_turns")
            if isinstance(raw_comment_turns, dict):
                for k, values in raw_comment_turns.items():
                    if isinstance(values, list):
                        kept_turns = []
                        for v in values:
                            try:
                                kept_turns.append(float(v))
                            except (TypeError, ValueError):
                                continue
                        comment_turns[str(k)] = kept_turns
            def _string_map(name: str) -> Dict[str, str]:
                raw = data.get(name)
                if not isinstance(raw, dict):
                    return {}
                return {str(k): str(v) for k, v in raw.items()}
            return cls(processed_ids=processed, last_poll=data.get("last_poll"),
                       failures=failures, tracking_open=tracking_open,
                       round_reports=round_reports, pending_reports=pending_reports,
                       blocked_closes=blocked_closes, blocked_reported=blocked_reported,
                       deliberate_closes=deliberate_closes,
                       parent_notes=parent_notes,
                       auto_closed_parents=_string_map("auto_closed_parents"),
                       monitor_baseline=monitor_baseline, monitor_seen=monitor_seen,
                       monitor_pending=monitor_pending, monitor_turns=monitor_turns,
                       comment_cursors=_string_map("comment_cursors"),
                       processed_comments=_string_map("processed_comments"),
                       comment_keys=_string_map("comment_keys"),
                       comment_pending=comment_pending,
                       comment_turns=comment_turns)
        except Exception as exc:
            logger.warning("could not load notification state from %s: %s", path, exc)
            return cls()

    def save(self, path: Optional[Path]) -> None:
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "processed_ids": self.processed_ids,
                "last_poll": self.last_poll or _utc(),
                "failures": self.failures,
                "tracking_open": self.tracking_open,
                "round_reports": self.round_reports,
                "pending_reports": self.pending_reports,
                "blocked_closes": self.blocked_closes,
                "blocked_reported": self.blocked_reported,
                "deliberate_closes": self.deliberate_closes,
                "parent_notes": self.parent_notes,
                "auto_closed_parents": self.auto_closed_parents,
                "monitor_baseline": self.monitor_baseline,
                "monitor_seen": self.monitor_seen,
                "monitor_pending": self.monitor_pending,
                "monitor_turns": self.monitor_turns,
                "comment_cursors": self.comment_cursors,
                "processed_comments": self.processed_comments,
                "comment_keys": self.comment_keys,
                "comment_pending": self.comment_pending,
                "comment_turns": self.comment_turns,
            }
            tmp = path.with_suffix(f".tmp-{os.getpid()}-{int(time.time())}")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            logger.warning("could not save notification state to %s: %s", path, exc)

    def is_processed(self, notif_id: str, updated_at: str = "", refire: bool = True) -> bool:
        """Handled, and not updated since. GitHub keeps one notification thread per issue or
        pull request and bumps its ``updated_at`` on every new event, so a new mention on
        an already-handled thread fires again. Both values are ISO-8601 UTC strings."""
        handled = self.processed_ids.get(str(notif_id))
        if handled is None:
            return False
        return not refire or not updated_at or handled >= updated_at

    def mark_processed(self, notif_id: str, ts: Optional[str] = None) -> None:
        """Record *ts* (the notification's own ``updated_at``, GitHub's clock) so a skewed
        local clock cannot swallow the next event; the processing time without one."""
        self.processed_ids.pop(str(notif_id), None)     # re-insert: pruning drops the oldest
        self.processed_ids[str(notif_id)] = ts or _utc()
        self.failures.pop(str(notif_id), None)          # a handled thread owes no retry
        # Prune if too large
        if len(self.processed_ids) > 2000:
            keys = list(self.processed_ids.keys())[:-1000]
            for k in keys:
                self.processed_ids.pop(k, None)

    def comment_processed(self, comment_id: str) -> bool:
        """Whether *comment_id* was already delivered (#875)."""
        return str(comment_id) in self.processed_comments

    def mark_comment(self, comment_id: str, ts: Optional[str] = None) -> None:
        """Record a comment id as handled, so the next poll never delivers it again."""
        key = str(comment_id)
        self.processed_comments.pop(key, None)
        self.processed_comments[key] = ts or _utc()
        if len(self.processed_comments) > 2000:
            for old in list(self.processed_comments)[:-1000]:
                self.processed_comments.pop(old, None)

    def comment_key_seen(self, key: str) -> bool:
        """Whether a comment with this source-independent fingerprint was delivered (#875)."""
        return str(key) in self.comment_keys if key else False

    def mark_comment_key(self, key: str, ts: Optional[str] = None) -> None:
        """Record a comment fingerprint so the other delivery path does not repeat it."""
        if not key:
            return
        self.comment_keys.pop(str(key), None)
        self.comment_keys[str(key)] = ts or _utc()
        if len(self.comment_keys) > 2000:
            for old in list(self.comment_keys)[:-1000]:
                self.comment_keys.pop(old, None)

    def record_failure(self, notif_id: str, poll_minutes: int = 5) -> int:
        """Count a failed turn and set when the thread may be retried; return the count."""
        previous = self.failures.get(str(notif_id)) or {}
        try:
            attempts = int(previous.get("attempts") or 0) + 1
        except (TypeError, ValueError):
            attempts = 1
        # One poll interval, then twice, then four times: a broken runtime costs one turn
        # per window instead of one turn per poll, without hiding the notification forever.
        minutes = max(1, int(poll_minutes or 1)) * (2 ** max(0, attempts - 1))
        self.failures[str(notif_id)] = {"attempts": attempts,
                                        "retry_after": _utc(time.time() + minutes * 60)}
        return attempts

    def attempts(self, notif_id: str) -> int:
        entry = self.failures.get(str(notif_id)) or {}
        try:
            return int(entry.get("attempts") or 0)
        except (TypeError, ValueError):
            return 0

    def backing_off(self, notif_id: str) -> bool:
        """Whether the failed thread is still waiting out its backoff window."""
        entry = self.failures.get(str(notif_id))
        if not entry:
            return False
        retry_after = str(entry.get("retry_after") or "")
        return bool(retry_after) and retry_after > _utc()

    def clear_failure(self, notif_id: str) -> None:
        self.failures.pop(str(notif_id), None)


@dataclass
class GitHubPollOutcome:
    polled_repos: List[str] = field(default_factory=list)
    notifications_seen: int = 0
    turns_queued: int = 0
    turns_skipped: int = 0
    errors: List[str] = field(default_factory=list)
    delivered_topics: List[Tuple[int, Optional[int]]] = field(default_factory=list)
    #: Issue #24: PRs whose checks were polled, and the wake turns run for the ones that
    #: reached a terminal state (``ci_wakes``) or had already been reported (``ci_skipped``).
    ci_watched: int = 0
    ci_wakes: int = 0
    ci_skipped: int = 0
    #: Issue #87: notifications answered without a turn -- older than ``github.backlog_hours``
    #: (``backlog_skipped``), or a bot's own CI/workflow activity (``quiet_skipped``).
    backlog_skipped: int = 0
    quiet_skipped: int = 0
    #: #827 / #531: monitoring turns, General cards and events deferred by the hourly cap.
    monitor_wakes: int = 0
    monitor_cards: int = 0
    monitor_deferred: int = 0
    #: #943: comment-driven turns deferred by their own hourly cap.
    comment_deferred: int = 0


#: How long a PR is watched for its checks before the watch is dropped. A PR whose checks
#: never report (no CI configured, a wedged runner) stops costing polls after this.
CI_WATCH_TTL_SECONDS = 12 * 3600.0
#: Bounds on the persisted numbers: the watches in flight and the reported results kept to
#: stop a duplicate wake.
MAX_CI_WATCHES = 20
MAX_CI_REPORTED = 500


def _ci_key(repo: str, number: int) -> str:
    return f"{repo}#{int(number)}"


@dataclass
class CIWatchState:
    """The PRs this agent waits on for CI, and which results it has already been woken for.

    Persisted so a restart neither forgets a watch nor wakes the agent twice for the same
    run: ``reported`` maps a PR to ``<head sha>:<state>``, and a wake is only run when that
    differs from what the API says now (a new push changes the sha; a re-run the state).
    """

    watches: Dict[str, Dict[str, Any]] = field(default_factory=dict)   # "repo#n" -> watch
    reported: Dict[str, str] = field(default_factory=dict)             # "repo#n" -> "sha:state"

    @classmethod
    def load(cls, path: Optional[Path]) -> "CIWatchState":
        if not path or not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return cls()
            raw_watches = data.get("watches")
            watches: Dict[str, Dict[str, Any]] = {}
            if isinstance(raw_watches, dict):
                for key, value in raw_watches.items():
                    if isinstance(value, dict) and value.get("repo") and value.get("number"):
                        watches[str(key)] = dict(value)
            raw_reported = data.get("reported")
            reported = ({str(k): str(v) for k, v in raw_reported.items()}
                        if isinstance(raw_reported, dict) else {})
            return cls(watches=watches, reported=reported)
        except Exception as exc:
            logger.warning("could not load CI watch state from %s: %s", path, exc)
            return cls()

    def save(self, path: Optional[Path]) -> None:
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"watches": self.watches, "reported": self.reported}
            tmp = path.with_suffix(f".tmp-{os.getpid()}-{int(time.time())}")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            logger.warning("could not save CI watch state to %s: %s", path, exc)

    def watch(self, repo: str, number: int, chat_id: int, thread_id: Optional[int],
              project: Optional[str] = None, now: Optional[float] = None) -> str:
        """Start watching a PR's checks. Watching twice is watching once (a re-registered
        watch keeps its original clock, so the TTL cannot be refreshed forever)."""
        key = _ci_key(repo, number)
        if key not in self.watches:
            if len(self.watches) >= MAX_CI_WATCHES:
                self.watches.pop(next(iter(self.watches)))
            self.watches[key] = {"repo": repo, "number": int(number), "chat_id": int(chat_id),
                                 "thread_id": thread_id, "project": project,
                                 "created_at": float(now if now is not None else time.time())}
        return key

    def drop(self, key: str) -> None:
        self.watches.pop(key, None)

    def merge_from(self, path: Optional[Path], *, keep_out: Any = ()) -> None:
        """Fold in what another writer added to ``path`` since this snapshot was loaded.

        The channel registers a watch whenever a reply names a PR, and a reply can run inside
        this poll's wake turn: that write lands on disk while a stale ``self`` is in memory.
        Saving it back unchanged would erase the new watch, so every save first reads the
        file and keeps the watches and results only it knows about (issue #24 review).
        ``keep_out`` names keys this poll dropped — they must not come back.
        """
        if not path:
            return
        on_disk = CIWatchState.load(path)
        for key, watch in on_disk.watches.items():
            if key not in keep_out and key not in self.watches:
                self.watches[key] = watch
        for key, revision in on_disk.reported.items():
            if key not in keep_out:
                self.reported.setdefault(key, revision)

    def reported_result(self, key: str) -> Optional[str]:
        return self.reported.get(key)

    def mark_reported(self, key: str, revision: str) -> None:
        self.reported.pop(key, None)              # re-insert: pruning drops the oldest
        self.reported[key] = revision
        while len(self.reported) > MAX_CI_REPORTED:
            self.reported.pop(next(iter(self.reported)))


def ci_state_file_for(config: AgentConfig) -> Optional[Path]:
    """Path to gh_ci-<alias>.json in the transport state dir."""
    try:
        from swarmly.telegram.poll import state_dir
        alias = re.sub(r"[^a-z0-9_.-]+", "_", config.identity.alias.lower()).strip("._") or "agent"
        return state_dir(config) / f"gh_ci-{alias}.json"
    except Exception:
        return None


def register_ci_watch(config: AgentConfig, repo: str, number: int, chat_id: int,
                      thread_id: Optional[int], project: Optional[str] = None,
                      state_path: Optional[Path] = None) -> bool:
    """Record that this agent waits on ``repo#number``'s checks (issue #24).

    Called when the agent reports on a pull request: the next polls ask GitHub for its checks
    and wake the agent once when they finish. False when the watcher is off (no ``github:``
    section or ``poll_minutes: 0``), in which case nothing is written.
    """
    if not config.github or config.github.poll_minutes <= 0 or not repo or not number:
        return False
    path = state_path if state_path is not None else ci_state_file_for(config)
    state = CIWatchState.load(path)
    key = state.watch(repo, number, chat_id, thread_id, project=project)
    state.save(path)
    logger.info("watching %s for CI: %s wakes when its checks finish", key,
                config.identity.alias)
    return True


def state_file_for(config: AgentConfig) -> Optional[Path]:
    """Path to gh_notifications-<alias>.json in transport state dir."""
    try:
        from swarmly.telegram.poll import state_dir
        alias = re.sub(r"[^a-z0-9_.-]+", "_", config.identity.alias.lower()).strip("._") or "agent"
        return state_dir(config) / f"gh_notifications-{alias}.json"
    except Exception:
        return None


class GitHubWatcher:
    """Background watcher for GitHub notifications directed at an agent."""

    def __init__(
        self,
        config: AgentConfig,
        client: Optional[GitHubClient] = None,
        state_path: Optional[Path] = None,
        channel: Optional[AgentChannel] = None,
    ) -> None:
        self.config = config
        self.client = client or GitHubClient(
            token_env=config.github.token_env if config.github else "GH_TOKEN",
            alias=config.identity.alias,
            # Issue #22: comments this watcher posts are redacted like the bus payloads.
            redact=Redactor.from_config(config).text,
        )
        self.state_path = state_path if state_path is not None else state_file_for(config)
        # Issue #24: the CI watches live beside the notification state (same directory, own
        # file), derived from the state path a caller gave so a test's temp dir holds both.
        self.ci_state_path = (
            state_path.with_name(f"{state_path.stem}-ci{state_path.suffix}")
            if state_path is not None else ci_state_file_for(config)
        )
        self.channel = channel
        self.state = NotificationState.load(self.state_path)
        self.ci_state = CIWatchState.load(self.ci_state_path)
        self._router: Optional[ProjectRouter] = None
        #: #827: the watcher's clock (None reads ``time.time`` live; tests may set a lambda
        #: to advance it for the hourly cap).
        self._clock: Optional[Callable[[], float]] = None

    def _may_poll(self) -> bool:
        """Whether this watcher may read the shared GitHub login right now.

        `is_coordinator()` answers from a fold the channel caches for a few seconds, which is
        fine for a display but not for a gate: a bot displaced a moment ago can still look like
        the coordinator and poll beside its successor. The channel's fence re-reads the lease
        before every side effect, so the poll asks that instead (#93, Codex's blocker).
        """
        if self.channel is None:
            return True                     # standalone `gh-poll --once`: the only reader
        fence = getattr(self.channel, "lease_fence", None)
        if callable(fence):
            try:
                return bool(fence())
            except Exception:                          # noqa: BLE001 - no answer is not authority
                logger.warning("github: the lease fence could not answer; not polling",
                               exc_info=True)
                return False
        return self._is_coordinator()

    def _is_coordinator(self) -> bool:
        """Only the coordinator posts the round report or handles notifications (#83).

        The answer comes from the bus lease, through the channel's one gate, and from nowhere
        else: falling back to the configured role is how a returning coordinator keeps polling
        beside the acting one while both read the same shared GitHub login. No authority is a
        peer, and a peer stays quiet.
        """
        if self.channel is None or not hasattr(self.channel, "is_coordinator"):
            return False
        try:
            return bool(self.channel.is_coordinator())
        except Exception:                              # noqa: BLE001 - no answer is not authority
            logger.warning("github: the coordinator gate could not answer; staying quiet",
                           exc_info=True)
            return False

    async def _deliver(self, project: Optional[ProjectSettings], incoming: IncomingMessage,
                       chat_id: int, thread_id: Optional[int],
                       router: Optional[ProjectRouter], *, review: bool = False) -> Any:
        """Run one GitHub-driven turn in the project's topic and post its answer."""
        if self.channel is None:                 # the CLI path: no topic to post into
            return await self._standalone_reply(project, incoming, thread_id, router)
        if callable(getattr(type(self.channel), "run_transport_turn", None)):
            # The full turn path (#237): recap, notes, lock, and the reply's WAIT/ROLE lines.
            # #886: the brief keeps its project so General's gate routes within it.
            return await self.channel.run_transport_turn(
                incoming.text, chat_id, thread_id,
                project=incoming.project, project_repo=incoming.project_repo,
                review=bool(review))
        adapter = (
            self.channel._adapter_for(chat_id, thread_id)
            if hasattr(self.channel, "_adapter_for")
            else self.channel.adapter
        )
        admitted = getattr(self.channel, "admitted", None)
        if admitted is not None:
            # The topic's turn lock and a parallel-turn slot, like a chat turn:
            # never two turns at once in one checkout.
            async with admitted(chat_id, thread_id):
                reply = await adapter.respond(incoming)
        else:
            reply = await adapter.respond(incoming)
        if reply and reply.text:
            await self.channel.send(reply.text, chat_id=chat_id, thread_id=thread_id, token=True)
        return reply

    async def _standalone_reply(self, project: Optional[ProjectSettings],
                                incoming: IncomingMessage, thread_id: Optional[int],
                                router: Optional[ProjectRouter]) -> Any:
        """The same turn with no channel (the CLI path): an adapter for the checkout."""
        from swarmly.telegram.channel import build_adapter
        # A CI wake may name no project (the topic is not bound to one): the adapter's own
        # checkout is then the workdir, as it is for any turn outside a project topic.
        workdir = (router.workdir_for(project, thread_id or 0)
                   if project is not None and router is not None else self.config.adapter.cwd)
        adapter_cfg = dataclasses.replace(self.config.adapter, cwd=str(workdir))
        cfg = dataclasses.replace(self.config, adapter=adapter_cfg)
        adapter = build_adapter(cfg, transport=False)
        try:
            return await adapter.respond(incoming)
        finally:
            await adapter.close()

    async def _gh(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous GitHubClient call off the event loop (#833)."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _item_states(self, repo: str, issue: Any,
                           refs: Optional[List[int]] = None, *,
                           parent_close: Any = _NO_CLOSE,
                           ignore_not_planned: bool = False) -> List[Tuple[int, Optional[str]]]:
        """``(number, why it blocks)`` for every item the issue's body lists (#65, #227).

        ``refs`` is the list to read; the default is the broad reading
        (:func:`tracking_item_refs`) the round-end refusal uses. The parent close passes the
        narrow one (:func:`listed_item_refs`), because closing acts on what a body *states*.
        An item of a parent closed ``not_planned`` does not block (#910 item 4): the parent
        was deliberately abandoned, not waiting on its items.

        One ``gh api`` call per item answers for an issue *or* a pull request at once, the
        same call saying which it is (``ref_kind_state``): a closed issue is done and a closed
        pull request never landed, with no second ``pr view`` that fails with GraphQL
        "Could not resolve to a PullRequest" on every issue number (#227, #721).
        """
        states: List[Tuple[int, Optional[str]]] = []
        if refs is None:
            refs = tracking_item_refs(getattr(issue, "body", "") or "",
                                      int(getattr(issue, "number", 0) or 0))
        if str(getattr(issue, "state", "")).upper() == "CLOSED" \
                and not ignore_not_planned:
            close = parent_close
            if close is _NO_CLOSE:
                number = getattr(issue, "number", None)
                close = (await self._tracking_close_details(repo, int(number))
                         if number is not None else None)
            if self._close_field(close, "state_reason").lower() == "not_planned":
                return [(int(number), None) for number in refs]
        for number in refs:
            try:
                answer = await self._gh(self.client.ref_kind_state, repo, number)
                if answer is None:
                    states.append((number, "unchecked"))
                    continue
                state, is_pr = answer
                states.append((number, item_blocker(str(state or "").upper(),
                                                    is_pr=bool(is_pr))))
            except GitHubError as exc:
                logger.warning("could not read item #%s of %s: %s", number, repo, exc)
                states.append((number, "unchecked"))
        return states

    async def _open_items(self, repo: str, issue: Any, *,
                          close: Any = _NO_CLOSE,
                          ignore_not_planned: bool = False) -> List[str]:
        """The items of a tracking issue that still block its close (#65), as ``#12 open``."""
        return [f"#{number} {why}" for number, why in await self._item_states(
            repo, issue, parent_close=close, ignore_not_planned=ignore_not_planned) if why]

    async def _close_finished_parent(self, repo: str, issue: Any,
                                     outcome: GitHubPollOutcome) -> bool:
        """Close a parent issue whose every listed slice has landed (#227 item 2).

        A parent states its slices as a checklist or as a "split into #a, #b" line, and it is
        closed once every one of them is merged (a pull request) or closed (an issue). A body
        that only *mentions* numbers states nothing, so it is never closed from here. One line
        says which slices landed, and **the state of each item decides, never a ticked box**: a
        tick says the coordinator believes it landed, and the close is the transport's, so it
        checks. An item GitHub could not answer for stays open, because a wrong close is a
        round ended early and a late close is only late.

        Returns whether it closed the issue, and leaves the caller's ``issue`` marked CLOSED
        so the same poll sees the round end rather than one poll later.
        """
        if str(getattr(issue, "state", "")).upper() == "CLOSED":
            return False
        number = int(getattr(issue, "number", 0) or 0)
        key = f"{repo}#{number}"
        if key in self.state.round_reports or key in self.state.pending_reports:
            # Closed already and its round end queued: a GitHub that still answers OPEN for a
            # moment must not earn a second comment.
            return False
        body = getattr(issue, "body", "") or ""
        refs, listed = listed_item_refs(body, number)
        if not listed:
            # The body mentions numbers; it does not state its slices. Closing on a mention is
            # how #189 would close with two of its own items still open (#227 review).
            logger.debug("parent %s#%s states no slices (a mention is not a listing); left open",
                         repo, number)
            return False
        unlisted = unticked_unlisted_lines(body, number)
        if unlisted:
            # #1119: an unticked line without a slice is still open work GitHub cannot check
            # by number, so it blocks the close.
            logger.debug("parent %s#%s stays open: unticked line(s) name no slice: %s",
                         repo, number, "; ".join(unlisted))
            return False
        moved = moved_item_refs(body, number)
        states = await self._item_states(repo, issue, refs) if refs else []
        if refs and not states:
            return False                              # nothing to read: not a parent
        blockers = [(item, why) for item, why in states if why]
        if blockers:
            logger.debug("parent %s#%s stays open: %s", repo, number,
                         ", ".join(f"#{item} {why}" for item, why in blockers))
            return False
        landed_parts = ", ".join(f"#{item}" for item, _why in states)
        moved_parts = ", ".join(f"#{item}" for item in moved)
        if landed_parts and moved_parts:
            landed = f"{landed_parts}; moved: {moved_parts}"
            detail = f"{landed_parts} landed; {moved_parts} moved elsewhere"
        elif landed_parts:
            landed = detail = landed_parts
        elif moved_parts:
            landed = f"moved: {moved_parts}"
            detail = f"{moved_parts} moved elsewhere"
        else:
            landed = detail = "no remaining slices"
        landing_key = ",".join(str(item) for item, _why in sorted(states)) \
            + "|" + ",".join(str(item) for item in sorted(moved))
        if self.state.auto_closed_parents.get(key) == landing_key:
            # #1119 item 3: the transport closed this parent for these same landed slices and
            # it was reopened since; the admin's or coordinator's reopen stands.
            logger.debug("parent %s#%s stays open: reopened after landing the same slices (%s)",
                         repo, number, landed)
            return False
        # The note says "this landing was already announced", and it carries **which** landing
        # (#238): a note from an earlier poll whose slices have moved on must not silence the
        # close that finally works. Before this it was a bare timestamp, so the reason for a
        # close was suppressed for ever after one failed attempt, and a parent could end up
        # closed with nobody able to account for why.
        said = self.state.parent_notes.get(key) or ""
        announced = said.split("|", 1)[1] if "|" in said else ""
        comment = "" if announced == landed and announced else (
            f"Every listed slice has landed or moved elsewhere ({detail}), so this parent "
            f"closes itself. — the transport")
        if not await self._gh(self.client.close_issue, repo, number, comment):
            # The line goes out once per landing, not on every poll: a close that keeps
            # failing for the same reason is retried without re-posting its comment (#227
            # review). A landing that changed earns its own line (#238).
            if comment:
                self.state.parent_notes[key] = f"{_utc()}|{landed}"
            outcome.errors.append(f"{repo}#{number}: could not close a finished parent issue")
            return False
        issue.state = "CLOSED"
        self.state.parent_notes.pop(key, None)
        self.state.auto_closed_parents[key] = landing_key
        if len(self.state.auto_closed_parents) > 500:
            for old_key in list(self.state.auto_closed_parents)[:-250]:
                self.state.auto_closed_parents.pop(old_key, None)
        logger.info("parent %s#%s closed: every listed item landed (%s)", repo, number, landed)
        return True

    @staticmethod
    def _close_field(info: Any, name: str) -> str:
        """Read a close-detail field from an issue-close object or mapping; "" if unreadable."""
        if info is None:
            return ""
        value = info.get(name, "") if isinstance(info, dict) else getattr(info, name, "")
        return value.strip() if isinstance(value, str) else ""

    @classmethod
    def _has_close_fields(cls, info: Any) -> bool:
        """Whether a close-details answer carries any readable field (#910)."""
        return any(cls._close_field(info, name)
                   for name in ("actor", "state_reason", "closed_at", "comment"))

    def _admin_logins(self) -> set:
        """The admin's configured GitHub logins, lower case, ``@`` stripped (#910)."""
        github = self.config.github
        names = set()
        for raw in (getattr(github, "admin_logins", None) or ()):
            clean = str(raw or "").strip().lstrip("@").lower()
            if clean:
                names.add(clean)
        return names

    async def _tracking_close_details(self, repo: str, number: int) -> Any:
        """Who closed ``repo#number``, GitHub's reason, and the closing comment (#910).

        Falls back to the older ``(actor, closed_at)`` read when the detailed probe is absent
        or answers nothing readable. ``None`` means unreadable: the caller fails safe with a
        notice and no turn, never the reopen wake.
        """
        probe = getattr(self.client, "issue_close_details", None)
        details = None
        if callable(probe):
            try:
                details = await self._gh(probe, repo, number)
            except Exception:                              # noqa: BLE001 - unknown, never silent
                logger.warning("tracking close: could not read close details for %s#%s",
                               repo, number, exc_info=True)
                details = None
        if self._has_close_fields(details):
            return details
        old_probe = getattr(self.client, "issue_close_info", None)
        if callable(old_probe):
            try:
                info = await self._gh(old_probe, repo, number)
            except Exception:                              # noqa: BLE001 - unknown, never silent
                logger.warning("tracking close: could not read who closed %s#%s",
                               repo, number, exc_info=True)
                info = None
            if isinstance(info, (tuple, list)) and len(info) == 2:
                actor = info[0].strip() if isinstance(info[0], str) else ""
                closed_at = info[1].strip() if isinstance(info[1], str) else ""
                if actor or closed_at:
                    return IssueClose(actor=actor, closed_at=closed_at)
        return details if self._has_close_fields(details) else None

    async def _classify_close(self, repo: str, close: Any) -> Tuple[str, str]:
        """Classify a close as ``deliberate``, ``unknown`` or ``external`` (#910).

        Deliberate: the swarm's own login, a configured admin login (or the repo owner as a
        weak fallback), or GitHub's ``state_reason == not_planned``. An unreadable answer or
        a blank actor is ``unknown`` -- fail safe: notice + no turn, but no deliberate-close
        marker (so a later reopen is not accused of overriding a known decision). Only a
        known closer outside those sets is ``external`` and wakes the coordinator.
        """
        if close is None:
            return "unknown", "closer unreadable"
        reason = self._close_field(close, "state_reason").lower()
        actor = self._close_field(close, "actor")
        if reason == "not_planned":
            return "deliberate", "not planned"
        who = actor.lower().lstrip("@")
        if not who:
            return "unknown", "closer unknown"
        if who in self._swarm_logins():
            return "deliberate", f"closed by the swarm ({actor})"
        if who in self._admin_logins():
            return "deliberate", f"closed by the admin ({actor})"
        owner_probe = getattr(self.client, "repo_owner", None)
        if callable(owner_probe):
            try:
                owner = await self._gh(owner_probe, repo)
            except Exception:                              # noqa: BLE001 - unknown, never silent
                logger.warning("tracking close: could not read owner of %s",
                               repo, exc_info=True)
                owner = ""
            if isinstance(owner, str) and owner.strip().lstrip("@").lower() == who:
                return "deliberate", f"closed by the repo owner/admin ({actor})"
        return "external", ""

    def _deliberate_close_notice(self, repo: str, number: int, issue: Any, close: Any,
                                 blockers: List[str], *, why: str = "") -> str:
        """One line for a deliberate or unknown close (#910); never a turn."""
        title = str(getattr(issue, "title", "") or "(untitled)")
        actor = self._close_field(close, "actor")
        reason = self._close_field(close, "state_reason").lower()
        comment = " ".join(self._close_field(close, "comment").split())
        if reason == "not_planned":
            how = " as not planned"
        elif why.startswith("closed by the swarm"):
            how = f" by the swarm ({actor})"
        elif why.startswith("closed by the admin") or \
                why.startswith("closed by the repo owner/admin"):
            how = f" by the admin ({actor})"
        elif actor:
            how = f" by {actor}"
        else:
            how = " (closer unknown)"
        items = ", ".join(blockers)
        if items:
            said = (f"GitHub: {repo}#{number} \"{title}\" was closed{how}; leaving it closed "
                    f"— still unfinished: {items}.")
        else:
            said = (f"GitHub: {repo}#{number} \"{title}\" was closed{how}; leaving it closed "
                    f"— no round report turn.")
        if comment:
            if len(comment) > 140:
                comment = comment[:137].rstrip() + "…"
            said += f" Closing comment: \"{comment}\""
        return said

    async def _flag_swarm_reopen(self, project: ProjectSettings, repo: str, number: int,
                                 deliberate: str) -> None:
        """Flag a swarm reopen of an issue deliberately closed (#910) -- notice + warning.

        Reads who reopened it; an admin or outside reopen is not flagged, and an unreadable
        answer stays quiet so a GitHub hiccup never becomes a false accusation. The caller
        already popped the deliberate marker, so one reopen is flagged once.
        """
        probe = getattr(self.client, "issue_reopen_actor", None)
        if not callable(probe):
            return
        try:
            actor = await self._gh(probe, repo, number)
        except Exception:                                  # noqa: BLE001 - never kills a poll
            logger.warning("tracking close: could not read who reopened %s#%s",
                           repo, number, exc_info=True)
            return
        if not isinstance(actor, str):
            return
        actor = actor.strip().lstrip("@")
        if not actor or actor.lower() not in self._swarm_logins():
            return
        logger.warning("tracking close: %s#%s was reopened by the swarm (%s) after a "
                       "deliberate close (%s); flagging for the admin", repo, number, actor,
                       deliberate)
        chat_id, thread_id = await self._event_place(project, repo, number, role="tracking")
        await self._quiet_notice(
            chat_id, thread_id,
            f"⚠️ GitHub: {repo}#{number} was reopened by the swarm ({actor}) after a "
            f"deliberate close; flagging for the admin — reopening needs the admin's go.")

    def _topic_decision_done(self, topic: Tuple[int, Optional[int]], repo: str,
                             number: int) -> bool:
        """Whether the linked topic's registry records this issue's phase done at/after the
        close, posted by someone other than GitHub (#910 item 3).

        That is the cross-topic decision carried into the linked topic's registry (for
        example ``PHASE: #620 done`` written from another topic): a later wake there must
        not ask the coordinator to reopen the issue.
        """
        if topic[1] is None:
            return False
        state_link = getattr(self.channel, "state_link", None)
        store = getattr(state_link, "store", None)
        reader = getattr(store, "read", None)
        if not callable(reader):
            return False
        try:
            from swarmly.state import keys as K
            data = reader(K.topic(int(topic[1])))
        except Exception:                              # noqa: BLE001 - a lookup, not a gate
            logger.debug("github: could not read topic %s history", topic[1], exc_info=True)
            return False
        if not isinstance(data, dict):
            return False
        pattern = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d+)",
                             re.I)
        targets = set()
        for link in data.get("links") or []:
            if not isinstance(link, dict):
                continue
            found = pattern.match(str(link.get("ref") or ""))
            if not found:
                continue
            if found.group(1).lower() == repo.lower() and int(found.group(2)) == int(number):
                targets.add(str(link.get("id") or ""))
        if not targets:
            return False
        latest: Dict[str, Dict[str, Any]] = {}
        for change in data.get("history") or []:
            if not isinstance(change, dict) or change.get("field") != "phase":
                continue
            link_id = str(change.get("link") or "")
            if link_id in targets:
                latest[link_id] = change          # in order: the last phase change wins
        for change in latest.values():
            if change.get("to") != "done":
                continue
            by = str(change.get("by") or "").strip().lower()
            if by not in ("", "github"):
                return True
        return False

    async def _record_close_decision(self, thread_id: Optional[int], repo: str, number: int,
                                     *, issue: Any, blockers: List[str], close: Any,
                                     why: str = "") -> bool:
        """Write a respected close decision into the linked topic's registry (#910 item 3).

        The linked topic gets the issue marked done (history or its work link) and every open
        or moved-away item re-homed as its own work link. Never fails a poll.
        """
        if thread_id is None or self.channel is None:
            return False
        state_link = getattr(self.channel, "state_link", None)
        record = getattr(state_link, "record_close_decision", None)
        if not callable(record):
            return False
        items: List[int] = []
        for text in blockers:
            found = re.match(r"#(\d+)", str(text).strip())
            if found:
                num = int(found.group(1))
                if num not in items:
                    items.append(num)
        body = str(getattr(issue, "body", "") or "")
        for num in moved_item_refs(body, number):
            if num not in items:
                items.append(num)
        try:
            result = record(int(thread_id), repo, int(number), items=items, by="transport",
                            closed_at=self._close_field(close, "closed_at"), note=why)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:                              # noqa: BLE001 - never kill a poll
            logger.warning("tracking close: could not record the %s#%s decision in topic %s",
                           repo, number, thread_id, exc_info=True)
            return False

    async def _wake_on_tracking_close(self, project: ProjectSettings,
                                      outcome: GitHubPollOutcome,
                                      router: ProjectRouter) -> None:
        """Wake the coordinator to post the round report when a tracking issue closes.

        GitHub sends no notification for a closure, so the poller remembers which labelled
        issues were open and reports a number that is now closed. One report per closure:
        an issue that stays closed is quiet on the next poll, a reopened-and-closed one is a
        new round end. The report goes to the topic the registry links to the tracking issue
        as ``tracking``; the project's home topic, else General, when no topic links it (#866).
        A failed turn backs off and is given up loudly, like a notification.
        """
        github = self.config.github
        if not self._is_coordinator() or github is None:
            return
        label = (github.tracking_label or "").strip()
        if not label:
            return
        repo = project.repo
        try:
            issues = await self._gh(self.client.issues_with_label, repo, label)
        except GitHubError as exc:
            # Not "no round ended": a broken gh would silently swallow every round report.
            outcome.errors.append(f"{repo}: {exc}")
            return

        # #227 item 2: a parent whose every listed slice has landed closes itself, before the
        # open/closed split below -- so the close this poll makes is the round end this poll
        # reports, not one a later poll notices. A parent the transport closed counts as one
        # that was open before this poll: its close is still the round end it earns.
        closed_by_us = set()
        for issue in list(issues):
            try:
                if await self._close_finished_parent(repo, issue, outcome):
                    closed_by_us.add(int(getattr(issue, "number", 0) or 0))
            except GitHubError as exc:
                outcome.errors.append(f"{repo}#{getattr(issue, 'number', '?')}: {exc}")

        open_now = sorted({int(i.number) for i in issues if str(i.state).upper() != "CLOSED"})
        closed_now = {int(i.number): i for i in issues
                      if str(i.state).upper() == "CLOSED"}
        previously_open = set(self.state.tracking_open.get(repo) or []) | closed_by_us
        for number in open_now:
            # Reopened: the round runs again, so its next closure earns its own report.
            report_key = f"{repo}#{number}"
            deliberate = self.state.deliberate_closes.pop(report_key, None)
            self.state.round_reports.pop(report_key, None)
            self.state.pending_reports.pop(report_key, None)
            self.state.blocked_closes.pop(report_key, None)
            self.state.blocked_reported.pop(report_key, None)
            if deliberate is not None:
                await self._flag_swarm_reopen(project, repo, number, deliberate)
        self.state.tracking_open[repo] = open_now

        # A closure is queued once and stays queued until a report is actually posted, so a
        # failed turn is retried on a later poll instead of losing the round end.
        for number in sorted(previously_open & set(closed_now)):
            report_key = f"{repo}#{number}"
            if report_key in self.state.round_reports:
                continue
            issue = closed_now[number]
            close = None
            kind = "external"
            why = ""
            if number not in closed_by_us:
                close = await self._tracking_close_details(repo, number)
                kind, why = await self._classify_close(repo, close)
            blockers = await self._open_items(repo, issue, close=close,
                                               ignore_not_planned=True)
            place: Optional[Tuple[int, Optional[int]]] = None
            cross_done = False
            if blockers and kind == "external":
                place = await self._event_place(project, repo, number, role="tracking")
                cross_done = self._topic_decision_done(place, repo, number)
            quiet = (bool(blockers) and kind in ("deliberate", "unknown")) \
                or cross_done
            if quiet:
                # Issue #65: a tracking issue closed with work still open is not a round end.
                # #910: a close the swarm/admin decided, one whose closer is unknown, one
                # whose parent closed not_planned, or one whose linked topic already recorded
                # the decision gets one notice line and no turn -- never the reopen wake.
                # State-keyed like blocked_reported so a repeated poll or the CLI path never
                # double-notices; pending_reports/blocked_closes are cleared so no retry path
                # treats the closure as pending. Only a known deliberate close earns the
                # marker a later swarm reopen is flagged against.
                if place is None:
                    place = await self._event_place(project, repo, number, role="tracking")
                chat_id, thread_id = place
                self.state.blocked_closes.pop(report_key, None)
                self.state.pending_reports.pop(report_key, None)
                already = report_key in self.state.blocked_reported
                self.state.blocked_reported[report_key] = _utc()
                if kind == "deliberate":
                    self.state.deliberate_closes[report_key] = (
                        f"{self._close_field(close, 'actor')}|"
                        f"{self._close_field(close, 'state_reason').lower()}")
                else:
                    self.state.deliberate_closes.pop(report_key, None)
                if cross_done:
                    why = "registry records the issue done"
                actor = self._close_field(close, "actor")
                if actor and actor.lower().lstrip("@") in self._swarm_logins():
                    # #880 parity: name the item and the swarm login at warning.
                    logger.warning("tracking close: %s#%s was closed by the swarm itself "
                                   "(%s); leaving it closed without a round report",
                                   repo, number, actor)
                if not already:
                    await self._quiet_notice(
                        chat_id, thread_id,
                        self._deliberate_close_notice(repo, number, issue, close, blockers,
                                                      why=why))
                await self._record_close_decision(thread_id, repo, number, issue=issue,
                                                  blockers=blockers, close=close, why=why)
                logger.info("tracking issue %s closed quietly (%s); notified without a turn",
                            report_key, why)
                continue
            if blockers:
                # Issue #65: a tracking issue closed with work still open is not a round
                # end. Nothing is reported; the coordinator is told what is missing, once.
                self.state.blocked_closes[report_key] = ", ".join(blockers)
                self.state.pending_reports.setdefault(report_key, issue.title or "(untitled)")
                logger.warning("tracking issue %s closed with items still open: %s",
                               report_key, ", ".join(blockers))
                continue
            self.state.blocked_closes.pop(report_key, None)
            self.state.blocked_reported.pop(report_key, None)
            place = await self._event_place(project, repo, number, role="tracking")
            moved = moved_item_refs(getattr(issue, "body", "") or "", number)
            record_decision = kind in ("deliberate", "unknown") or bool(moved)
            if await self._round_already_reported(
                    repo, number, closed_by_us=number in closed_by_us, topic=place):
                # The coordinator already reported this round; record the closure handled so
                # the same close never wakes a second report.
                self.state.round_reports[report_key] = _utc()
                self.state.pending_reports.pop(report_key, None)
                if record_decision:
                    await self._record_close_decision(
                        place[1], repo, number, issue=issue, blockers=[], close=close, why=why)
                continue
            self.state.pending_reports.setdefault(report_key, issue.title or "(untitled)")
            if record_decision:
                await self._record_close_decision(
                    place[1], repo, number, issue=issue, blockers=[], close=close, why=why)

        for report_key in sorted(self.state.pending_reports):
            repo_key, _, number_text = report_key.rpartition("#")
            if repo_key != repo:
                continue
            number = int(number_text)
            chat_id, thread_id = await self._event_place(project, repo, number,
                                                          role="tracking")
            failure_key = f"tracking:{report_key}"
            if report_key in self.state.round_reports:
                self.state.pending_reports.pop(report_key, None)
                continue
            if self.state.backing_off(failure_key):
                logger.debug("round report for %s is backing off after a failed turn",
                             report_key)
                outcome.turns_skipped += 1
                continue
            title = self.state.pending_reports[report_key] or "(untitled)"
            still_open = self.state.blocked_closes.get(report_key)
            if still_open:
                turn_text = (
                    f"GitHub tracking issue {repo}#{number} \"{title}\" was CLOSED, but the "
                    f"round is not over: {still_open} -- so there is no round report to post "
                    f"yet. If an admin approved this close (check the closing comment), leave "
                    f"it closed and record the open items as separate work. Otherwise ask the "
                    f"admin before you reopen."
                )
            else:
                turn_text = (
                    f"GitHub tracking issue closed: {repo}#{number} \"{title}\" is CLOSED, so "
                    f"the round is over: post the round report now -- what landed (PRs and "
                    f"merge commits), what is still open, and what the human decides next."
                )
            try:
                from swarmly.telegram.topics import context_block_reason, context_for
                blocked = context_block_reason(
                    chat_id, thread_id, self.config.identity.home_channel_id)
                if blocked:
                    self.state.pending_reports.pop(report_key, None)
                    self.state.round_reports[report_key] = _utc()
                    outcome.errors.append(f"round report for {report_key}: refused: {blocked}")
                    logger.error("round report for %s refused: %s", report_key, blocked)
                    continue
                ctx = context_for(chat_id, thread_id, self.config.identity.home_channel_id)
                incoming = IncomingMessage(
                    text=turn_text,
                    author_alias="GitHub",
                    context_id=ctx,
                    project=project.key,
                    project_repo=repo,
                )
                if self.channel is not None:
                    reply = await self._deliver(project, incoming, chat_id, thread_id, router)
                else:
                    reply = await self._standalone_reply(project, incoming, thread_id, router)
            except Exception as exc:
                outcome.errors.append(f"round report for {report_key}: {exc}")
                logger.exception("failed to post the round report for %s: %s", report_key, exc)
                continue

            if not getattr(reply, "ok", True):
                failed = str(getattr(reply, "error", "") or "the turn did not complete")
                attempts = self.state.record_failure(
                    failure_key, poll_minutes=github.poll_minutes)
                if attempts >= MAX_TURN_ATTEMPTS:
                    # Given up loudly, and recorded so one broken round does not retry forever.
                    self.state.pending_reports.pop(report_key, None)
                    self.state.round_reports[report_key] = _utc()
                    outcome.errors.append(
                        f"round report for {report_key}: gave up after {attempts} failed "
                        f"turns: {failed}")
                    logger.error("gave up on the round report for %s after %s failed turns: %s",
                                 report_key, attempts, failed)
                else:
                    outcome.errors.append(
                        f"round report for {report_key}: turn failed ({failed}); retry "
                        f"{attempts}/{MAX_TURN_ATTEMPTS}")
                    logger.warning("round report for %s: turn failed (%s); retry %s/%s",
                                   report_key, failed, attempts, MAX_TURN_ATTEMPTS)
                continue

            self.state.clear_failure(failure_key)
            self.state.pending_reports.pop(report_key, None)
            if still_open:
                # Announced once; the issue stays closed and quiet until it is reopened.
                self.state.blocked_reported[report_key] = _utc()
                self.state.blocked_closes.pop(report_key, None)
            else:
                self.state.round_reports[report_key] = _utc()
            outcome.turns_queued += 1
            outcome.delivered_topics.append((chat_id, thread_id))
            logger.info("round report queued for %s in %s/%s", report_key, chat_id, thread_id)
        if len(self.state.round_reports) > 500:
            for key in list(self.state.round_reports)[:-250]:
                self.state.round_reports.pop(key, None)

    def _effective_projects(self) -> Dict[str, Any]:
        from collections.abc import Mapping
        if self.channel is not None and hasattr(self.channel, "effective_projects"):
            eff = self.channel.effective_projects()
            if isinstance(eff, Mapping):
                return dict(eff)
        from swarmly.telegram.projects import merge_projects
        records = None
        if str(getattr(getattr(self.config, "state", None), "backend", "off") or "off").lower() == "telegram":
            try:
                from swarmly.state import keys as K
                from swarmly.state.log import StateLog
                from swarmly.telegram.channel import _state_file
                cache_path = _state_file(self.config, "state")
                if cache_path is not None and cache_path.is_file():
                    log = StateLog.load(json.loads(cache_path.read_text(encoding="utf-8")))
                    records = {}
                    for sk in log.keys("project/"):
                        pk = K.project_of(sk)
                        val = log.value(sk)
                        if pk and isinstance(val, dict):
                            records[pk] = val
            except Exception:                      # noqa: BLE001 - best effort cache read
                records = None
        return merge_projects(self.config, records)

    # -- #827 / #531: per-project monitoring -----------------------------------------
    def _now(self) -> float:
        try:
            clock = self._clock if self._clock is not None else time.time
            return float(clock())
        except Exception:                                  # noqa: BLE001 - a clock never kills a poll
            return time.time()

    def _clear_monitor_state(self, pkey: str) -> None:
        """Forget a project's baseline/pending so turning monitoring on (or giving it its
        first member) starts with a fresh baseline."""
        self.state.monitor_baseline.pop(pkey, None)
        self.state.monitor_seen.pop(pkey, None)
        self.state.monitor_pending.pop(pkey, None)
        self.state.monitor_turns.pop(pkey, None)
        self.state.comment_pending.pop(pkey, None)
        self.state.comment_turns.pop(pkey, None)

    def _home_place(self, project: Any) -> Optional[Tuple[int, Optional[int]]]:
        thread = project_home_topic(project)
        home = self.config.identity.home_channel_id
        if thread is None or not home:
            return None
        return int(home), int(thread)

    def _linked_topic(self, repo: str, number: Optional[int], *,
                      role: Optional[str] = None) -> Optional[Tuple[int, Optional[int]]]:
        """The topic the registry explicitly links to ``repo#number`` (#866/#875).

        A lookup in ``topic/<id>.links``, repo-scoped and, when *role* is given, role-scoped
        (a closed tracking issue follows its ``tracking`` link). Only open links are returned
        here; a closed link is the fallback in :meth:`_closed_linked_topic` (#886).
        """
        if self.channel is None or number is None or not repo:
            return None
        state_link = getattr(self.channel, "state_link", None)
        lookup = getattr(state_link, "open_topic_for_refs", None)
        if not callable(lookup):
            lookup = getattr(state_link, "topic_for_refs", None)
        if callable(lookup):
            try:
                found = lookup([f"#{int(number)}"], repo=repo, role=role)
            except Exception:                          # noqa: BLE001 - a lookup never kills a poll
                logger.debug("github: no registry link lookup for %s#%s", repo, number,
                             exc_info=True)
                found = None
            if isinstance(found, tuple) and len(found) == 2:
                place = (int(found[0]), found[1])
                if self._placement_guard_on(repo) and self._foreign_topic(repo, place):
                    return None                # another project's open link is not linked here
                return place
            if inspect.ismethod(lookup):
                # A real registry answered: no open link means none. Never fall through to
                # channel.topic_for_text, which must not route a closed link unchecked (#886).
                return None
        # A channel double without a registry state link can still answer the old lookup;
        # the real AgentChannel always passes *repo* into both paths (#875).
        finder = getattr(self.channel, "topic_for_text", None)
        if callable(finder):
            try:
                found = finder(f"#{int(number)}", repo=repo)
            except TypeError:
                try:
                    found = finder(f"#{int(number)}")
                except Exception:                      # noqa: BLE001 - keep the default
                    return None
            except Exception:                          # noqa: BLE001 - a lookup never kills a poll
                logger.debug("github: no topic lookup for %s#%s", repo, number,
                             exc_info=True)
                return None
            if isinstance(found, tuple) and len(found) == 2:
                place = (int(found[0]), found[1])
                if self._placement_guard_on(repo) and self._foreign_topic(repo, place):
                    return None                # another project's open link is not linked here
                return place
        return None

    def _closed_linked_topic(self, repo: str, number: Optional[int], *,
                             role: Optional[str] = None) -> Optional[Tuple[int, Optional[int]]]:
        """The topic whose *closed* registry link names ``repo#number`` (#886), if any."""
        if self.channel is None or number is None or not repo:
            return None
        state_link = getattr(self.channel, "state_link", None)
        lookup = getattr(state_link, "closed_topic_for_refs", None)
        if not callable(lookup):
            return None
        try:
            found = lookup([f"#{int(number)}"], repo=repo, role=role)
        except Exception:                              # noqa: BLE001 - a lookup never kills a poll
            logger.debug("github: no closed registry link lookup for %s#%s", repo, number,
                         exc_info=True)
            return None
        if isinstance(found, tuple) and len(found) == 2:
            return int(found[0]), found[1]
        return None

    async def _github_item_state(self, repo: str, number: Optional[int]) -> Optional[tuple]:
        """``(state, is_pr)`` from GitHub, or None when unreadable (#886)."""
        if number is None or not repo:
            return None
        classifier = getattr(self.client, "ref_kind_state", None)
        if not callable(classifier):
            return None
        try:
            answer = await self._gh(classifier, repo, int(number))
        except Exception:                              # noqa: BLE001 - a lookup never kills a poll
            logger.debug("github: could not read %s#%s state", repo, number, exc_info=True)
            return None
        if isinstance(answer, (tuple, list)) and len(answer) == 2:
            return answer[0], answer[1]
        return None

    async def _activate_link(self, thread_id: Any, repo: str, number: Optional[int], *,
                             is_pr: bool = False) -> bool:
        """Ask the registry to reopen the closed link that routed this event (#886)."""
        state_link = getattr(self.channel, "state_link", None) if self.channel else None
        activate = getattr(state_link, "activate_link", None)
        if not callable(activate) or number is None:
            return False
        try:
            result = activate(int(thread_id), repo, int(number), is_pr=is_pr)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:                              # noqa: BLE001 - never kill a poll
            logger.warning("github: could not reopen the link for %s#%s in topic %s",
                           repo, number, thread_id, exc_info=True)
            return False

    async def _linked_or_reopened_topic(self, repo: str, number: Optional[int], *,
                                        role: Optional[str] = None
                                        ) -> Optional[Tuple[int, Optional[int]]]:
        """The linked topic for ``repo#number`` (#886): an open link wins; else a closed link
        when GitHub still says the item is open and no other project owns that topic (the
        link is reopened); else None."""
        linked = self._linked_topic(repo, number, role=role)
        if linked is not None:
            return linked
        closed = self._closed_linked_topic(repo, number, role=role)
        if closed is None or self._foreign_topic(repo, closed):
            return None
        answer = await self._github_item_state(repo, number)
        if not answer or str(answer[0] or "").strip().lower() != "open":
            return None
        await self._activate_link(closed[1], repo, number, is_pr=bool(answer[1]))
        return closed

    async def _event_place(self, project: Any, repo: str, number: Optional[int], *,
                           role: Optional[str] = None) -> Tuple[int, Optional[int]]:
        """Where a GitHub event about ``repo#number`` goes (#866/#875/#886).

        The explicit registry link decides -- an open link first, then a closed one if the
        item is still open on GitHub (which reopens it); when no topic links the item, the
        project's home topic; else the project's only topic; else General. Never the first
        topic, and never another project's topic.
        """
        linked = await self._linked_or_reopened_topic(repo, number, role=role)
        if linked is not None and not self._foreign_topic(repo, linked):
            return linked
        fallback = (project_fallback_topic(project, self.config.identity.home_channel_id)
                    if project is not None else None)
        if fallback is not None:
            return fallback
        return int(self.config.identity.home_channel_id or 0), None

    def _foreign_topic(self, repo: str, place: Tuple[int, Optional[int]]) -> bool:
        """Whether *place* is another project's topic (the channel's one rule)."""
        if not callable(getattr(type(self.channel), "foreign_topic", None)):
            return False                               # the CLI path, or a test double
        return bool(self.channel.foreign_topic(repo, place))

    def _placement_guard_on(self, repo: str) -> bool:
        """Whether the project owning *repo* has the placement guard on (#1097)."""
        want = str(repo or "").strip().lower()
        if not want:
            return True
        try:
            projects = self._effective_projects()
        except Exception:                              # noqa: BLE001 - default on
            return True
        for project in projects.values():
            if str(getattr(project, "repo", "") or "").strip().lower() == want:
                return project_placement_guard(project)
        return True

    async def _ci_wake_place(self, project: Any, repo: str, number: int,
                             place: Tuple[int, Optional[int]]
                             ) -> Optional[Tuple[int, Optional[int]]]:
        """Where a CI result goes, decided when it arrives and not when the watch was stored.

        A watch keeps the place of the message that named the PR, which may be Swarm pulse
        or another project's topic. The PR's linked topic wins, then the topic that waits
        for the result when it is the same project's, then the project's home topic.
        """
        if not callable(getattr(type(self.channel), "repo_item_place", None)):
            return place                               # the CLI path, or a test double
        found = self.channel.repo_item_place(repo, number, place, keep_own=True)
        if found is not None:
            return int(found[0]), found[1]
        if project is None:
            return place
        if not project_placement_guard(project):
            # The switch off restores the pre-#1097 fallback (project topic else General).
            return await self._event_place(project, repo, number)
        # The project owns the repository but has no home topic or single topic to take the
        # result: None sends it to the Admin inbox with the project's name (#1097), never
        # General.
        return None

    def _swarm_logins(self) -> set:
        """Every GitHub login this swarm's bots act as, lower case, ``@`` stripped."""
        names = set()
        github = self.config.github
        if github is None:
            return names
        raw = [getattr(github, "login", "")]
        raw.extend(getattr(github, "logins", None) or ())
        for name in raw:
            clean = str(name or "").strip().lstrip("@").lower()
            if clean:
                names.add(clean)
        return names

    def _is_swarm_author(self, author: str) -> bool:
        """Whether a GitHub comment author is one of this swarm's own accounts/bots."""
        who = str(author or "").strip().lstrip("@").lower()
        if not who:
            return False
        return who in self._swarm_names() or who in self._swarm_logins()

    def _is_swarm_login(self, author: str) -> bool:
        """Whether a GitHub login is a configured swarm account (#967 security review).

        Only ``github.login`` / ``github.logins`` count: a Telegram alias or peer handle is
        not a GitHub account, so an outside account named like a bot is not the swarm's.
        """
        who = str(author or "").strip().lstrip("@").lower()
        return bool(who and who in self._swarm_logins())

    @staticmethod
    def _item_link(repo: str, number: Optional[int], subject_type: str = "") -> str:
        """Human GitHub URL for the event line (issue or pull request), or ``""``."""
        if not repo or number is None:
            return ""
        kind = "pull" if str(subject_type or "") == "PullRequest" else "issues"
        return f"https://github.com/{repo}/{kind}/{int(number)}"

    @staticmethod
    def _comment_field(comment: Any, name: str, default: Any = "") -> Any:
        """Read a comment field from an object or a mapping (client or test double)."""
        if isinstance(comment, dict):
            return comment.get(name, default)
        return getattr(comment, name, default)

    async def _poll_comments(self, project: Any, router: Optional[ProjectRouter],
                             outcome: GitHubPollOutcome) -> None:
        """Deliver new human issue/PR comments read directly from the repo (#875).

        Direct polling sees comments on threads the bot never subscribed to, so it cannot rely
        on notifications. Comments are de-duplicated by GitHub comment id and cross-checked
        with the notification path's fingerprint; a comment written by one of the swarm's own
        bots is skipped. A human comment wakes the topic's coordinator in the topic the
        repo-scoped registry link names, else the project's home topic, else General.
        """
        repo = str(getattr(project, "repo", "") or "")
        pkey = str(getattr(project, "key", "") or "")
        lister = getattr(self.client, "issue_comments", None)
        if not repo or not callable(lister):
            return
        cursor = self.state.comment_cursors.get(repo) or ""
        if not cursor:
            # #881 security: with no cursor yet, never start from the repo's oldest comment
            # (backlog_hours: 0 means no cutoff, not "replay all history"). Seed the cursor at
            # the backlog cutoff when one is configured, else at now, and deliver nothing older.
            github = self.config.github
            backlog = float(getattr(github, "backlog_hours", 0) or 0) if github else 0.0
            cutoff = _utc(self._now() - backlog * 3600.0) if backlog > 0 else _utc(self._now())
            cursor = cutoff
            self.state.comment_cursors[repo] = cursor
        since: Optional[str] = cursor
        try:
            fetched = await self._gh(lister, repo, since)
        except Exception as exc:                           # noqa: BLE001 - a poll must survive
            outcome.errors.append(f"{repo} comments: {exc}")
            logger.warning("comments for %s could not be polled: %s", repo, exc)
            return
        if not isinstance(fetched, list):
            return                                         # a test/dumb double with no answer
        comments = fetched
        new_cursor = cursor

        def advance(stamp: str) -> None:
            nonlocal new_cursor
            if stamp and stamp > new_cursor:
                new_cursor = stamp

        def stamp_of(comment: Any) -> str:
            return str(self._comment_field(comment, "updated_at", "")
                       or self._comment_field(comment, "created_at", "") or "")

        # Drop anything older than the seeded/current cursor even if a client ignored `since`.
        fresh = [c for c in comments if not stamp_of(c) or stamp_of(c) >= cursor]
        ordered = sorted(fresh, key=lambda c: (stamp_of(c),
                                               str(self._comment_field(c, "id", ""))))
        for raw in ordered:
            cid = str(self._comment_field(raw, "id", "") or "")
            stamp = stamp_of(raw)
            if not cid:
                advance(stamp)
                continue
            if self.state.comment_processed(cid):
                advance(stamp)
                continue
            number_raw = self._comment_field(raw, "number", None)
            try:
                number = int(number_raw) if number_raw is not None else None
            except (TypeError, ValueError):
                number = None
            if number is None:
                self.state.mark_comment(cid, stamp)
                advance(stamp)
                continue
            author = str(self._comment_field(raw, "author", "") or "")
            body = str(self._comment_field(raw, "body", "") or "")
            created = str(self._comment_field(raw, "created_at", "") or "")
            url = str(self._comment_field(raw, "url", "") or "")
            fingerprint = comment_fingerprint(repo, number, author, created, body)
            pending_key = f"comment:{cid}"
            if self._pending_comment(pkey, key=pending_key,
                                     fingerprint=fingerprint) is not None:
                logger.debug("comment %s on %s#%s is waiting in the comment digest",
                             cid, repo, number)
                continue
            if self.state.comment_key_seen(fingerprint):
                self.state.mark_comment(cid, stamp)
                advance(stamp)
                continue
            if self._is_swarm_author(author):
                self.state.mark_comment(cid, stamp)
                advance(stamp)
                logger.debug("github comment %s on %s#%s is the swarm's own; skipped",
                             cid, repo, number)
                continue
            place = await self._event_place(project, repo, number)
            chat_id, thread_id = place
            blocked = self._refused_topic(chat_id, thread_id)
            if blocked:
                self.state.mark_comment(cid, stamp)
                self.state.mark_comment_key(fingerprint, stamp)
                advance(stamp)
                outcome.errors.append(
                    f"comment {cid} on {repo}#{number}: refused: {blocked}")
                logger.error("comment %s on %s#%s refused: %s", cid, repo, number, blocked)
                continue
            # #942 security: anyone can comment on a public repo; fence the excerpt as
            # labelled untrusted external data so it cannot address the swarm or a command.
            text = (f"GitHub comment on {repo}#{number} by "
                    f"{author or 'a contributor'}:\n{fenced_excerpt(body)}")
            if url:
                text += f"\n{url}"
            ok = await self._post_info_only(chat_id, thread_id, text)
            if not ok:
                outcome.errors.append(
                    f"comment {cid} on {repo}#{number}: could not post information notice")
                break
            self.state.mark_comment(cid, stamp)
            self.state.mark_comment_key(fingerprint, stamp)
            advance(stamp)
            outcome.delivered_topics.append(place)
            logger.info("comment %s on %s#%s posted as information only in %s/%s",
                        cid, repo, number, chat_id, thread_id)
        if new_cursor and new_cursor != self.state.comment_cursors.get(repo):
            self.state.comment_cursors[repo] = new_cursor

    def _topic_phase_done_after(self, topic: Tuple[int, Optional[int]],
                                closed_at: str) -> bool:
        """Whether the linked topic's registry records a phase moved to ``done`` at or after
        the tracking issue closed (#866)."""
        if topic[1] is None:
            return False
        state_link = getattr(self.channel, "state_link", None)
        store = getattr(state_link, "store", None)
        reader = getattr(store, "read", None)
        if not callable(reader):
            return False
        try:
            from swarmly.state import keys as K
            data = reader(K.topic(int(topic[1])))
        except Exception:                              # noqa: BLE001 - a lookup, not a gate
            logger.debug("github: could not read topic %s history", topic[1], exc_info=True)
            return False
        if not isinstance(data, dict):
            return False
        for change in data.get("history") or []:
            if not isinstance(change, dict):
                continue
            by = str(change.get("by") or "").strip().lower()
            if change.get("field") == "phase" and change.get("to") == "done" \
                    and by not in ("", "github") \
                    and str(change.get("at") or "") >= closed_at:
                return True
        return False

    async def _round_already_reported(self, repo: str, number: int, *,
                                      closed_by_us: bool,
                                      topic: Tuple[int, Optional[int]]) -> bool:
        """Whether the round report for this closure was already posted (#866).

        Two looked-up signals: the swarm's own GitHub login closed the issue (the coordinator
        closed it itself) -- except a parent the watcher closed in this poll, whose close is
        still the round end it earns; or a ``PHASE: ... done`` was recorded in the linked topic
        at or after the close. An unknown answer never suppresses the report.
        """
        probe = getattr(self.client, "issue_close_info", None)
        info = None
        if callable(probe):
            try:
                info = await self._gh(probe, repo, number)
            except Exception:                          # noqa: BLE001 - unknown, never "already"
                logger.warning("tracking close: could not read who closed %s#%s",
                               repo, number, exc_info=True)
                info = None
        if not isinstance(info, tuple) or len(info) != 2:
            return False
        actor, closed_at = info
        actor = str(actor or "").strip().lstrip("@").lower()
        closed_at = str(closed_at or "").strip()
        if not closed_by_us and actor and actor in self._swarm_logins():
            # #880: this skip can lose the round report when the coordinator closed the issue
            # before reporting or a shared login closed it by hand, so say so at warning with
            # the item and the login.
            logger.warning("tracking close: %s#%s was closed by the swarm itself (%s); "
                           "not waking a second round report", repo, number, actor)
            return True
        if closed_at and self._topic_phase_done_after(topic, closed_at):
            logger.info("tracking close: %s#%s round already reported in %s/%s "
                        "(phase done after close)", repo, number, topic[0], topic[1])
            return True
        return False

    def _monitor_cap(self) -> int:
        channel = self.channel
        probe = getattr(channel, "monitor_turns_per_hour", None) if channel is not None else None
        try:
            if callable(probe):
                cap = probe()
            else:
                cap = getattr(self.config.limits, "monitor_turns_per_hour", 4)
            if isinstance(cap, bool) or not isinstance(cap, (int, float)):
                raise TypeError("not a number")
            return max(0, int(cap))
        except (TypeError, ValueError):
            return 4

    # -- #943: comment-driven turns have their own hourly cap and pending batch ----------
    def _comment_cap(self) -> int:
        """The hourly cap value, shared with monitoring; comment turns keep a separate
        bucket and pending batch so neither can starve the other (#882 security co-sign).

        A cap of 0 pauses comment-driven turns too: comments stay queued and are delivered
        once a positive cap is set, never dropped.
        """
        return self._monitor_cap()

    def _comment_turns_for(self, pkey: str) -> List[float]:
        now = self._now()
        kept: List[float] = []
        for raw in self.state.comment_turns.get(pkey, []):
            try:
                stamp = float(raw)
            except (TypeError, ValueError):
                continue
            if now - stamp < 3600.0:
                kept.append(stamp)
        return kept

    def _comment_slot_open(self, pkey: str) -> bool:
        return len(self._comment_turns_for(pkey)) < self._comment_cap()

    def _record_comment_turn(self, pkey: str) -> None:
        turns = self._comment_turns_for(pkey)
        turns.append(self._now())
        self.state.comment_turns[pkey] = turns[-50:]

    def _pending_comment(self, pkey: str, *, key: str = "",
                         fingerprint: str = "") -> Optional[Dict[str, Any]]:
        """The queued comment event matching *key* or *fingerprint*, if one waits (#943)."""
        for event in self.state.comment_pending.get(pkey) or []:
            if not isinstance(event, dict):
                continue
            if key and str(event.get("key") or "") == key:
                return event
            if fingerprint and str(event.get("fingerprint") or "") == fingerprint:
                return event
        return None

    def _defer_comment(self, pkey: str, event: Dict[str, Any]) -> None:
        """Queue one comment event for the digest (#943)."""
        self.state.comment_pending.setdefault(pkey, []).append(event)

    async def _ack_comment_event(self, event: Dict[str, Any],
                                 outcome: GitHubPollOutcome) -> None:
        """Mark one delivered pending comment acknowledged (#943)."""
        kind = str(event.get("kind") or "")
        fingerprint = str(event.get("fingerprint") or "")
        if kind == "notification":
            notif_id = str(event.get("notif_id") or "")
            updated = str(event.get("notif_updated") or "")
            if notif_id:
                self.state.mark_processed(notif_id, updated)
            if fingerprint:
                self.state.mark_comment_key(fingerprint, updated)
            if notif_id and self.config.github.mark_read:
                try:
                    await self._gh(self.client.mark_notification_read, notif_id)
                except Exception as exc:               # noqa: BLE001 - already delivered
                    outcome.errors.append(
                        f"notification {notif_id}: mark read failed ({exc})")
                    logger.warning("notification %s: mark read failed: %s", notif_id, exc)
            return
        cid = str(event.get("cid") or "")
        stamp = str(event.get("stamp") or "") or _utc()
        if cid:
            self.state.clear_failure(f"comment:{cid}")
            self.state.mark_comment(cid, stamp)
        if fingerprint:
            self.state.mark_comment_key(fingerprint, stamp)
        repo = str(event.get("repo") or "")
        if repo and stamp:
            current = self.state.comment_cursors.get(repo) or ""
            if stamp > current:
                self.state.comment_cursors[repo] = stamp

    async def _drain_comment_pending(self, project: Any,
                                     outcome: GitHubPollOutcome) -> None:
        """Deliver queued comment events as information-only notices (#943 / #967).

        Nothing waits on a model-turn cap any more: comments never start a turn, so each
        pending event is posted once to its target topic and acknowledged.
        """
        pkey = str(project.key)
        pending = [event for event in (self.state.comment_pending.get(pkey) or [])
                   if isinstance(event, dict)]
        if not pending:
            return
        remaining: List[Dict[str, Any]] = []
        for event in pending:
            place = (int(event.get("chat_id") or 0), event.get("thread_id"))
            text = str(event.get("text") or "")
            if not text:
                await self._ack_comment_event(event, outcome)
                continue
            ok = await self._post_info_only(place[0], place[1], text)
            if not ok:
                remaining.append(event)
                outcome.errors.append(
                    f"comment digest for {pkey}: could not post information notice")
                continue
            await self._ack_comment_event(event, outcome)
            outcome.delivered_topics.append(place)
            logger.info("comment digest for %s: posted one information-only notice in %s/%s",
                        pkey, place[0], place[1])
        if remaining:
            self.state.comment_pending[pkey] = remaining
        else:
            self.state.comment_pending.pop(pkey, None)

    async def _list_open(self, repo: str, names: Tuple[str, ...]) -> Optional[List[Dict[str, Any]]]:
        for name in names:
            fn = getattr(self.client, name, None)
            if not callable(fn):
                continue
            try:
                data = await self._gh(fn, repo)
            except Exception as exc:                       # noqa: BLE001 - a poll must not die
                logger.warning("monitoring: %s(%s) failed: %s", name, repo, exc)
                return None
            if data is None:
                return None
            if not isinstance(data, list):
                return []                                  # a mock or an unreadable answer
            return [row for row in data if isinstance(row, dict)]
        return []

    def _own_issue(self, project: Any, issue: Dict[str, Any]) -> bool:
        """Whether an open issue is the swarm's own and must not wake it (#531 no loops):
        already linked to a topic, a tracking issue, or opened by a swarm account.

        Decided by the author's GitHub login, never by a signature in the body (#967): a
        body signed with a bot's alias but opened by another account is not the swarm's.
        """
        number = issue.get("number")
        try:
            number_int = int(number) if number is not None else None
        except (TypeError, ValueError):
            number_int = None
        if number_int is not None and self.channel is not None:
            repo = str(getattr(project, "repo", "") or "")
            if self._linked_topic(repo, number_int) is not None:
                return True
        logins = self._swarm_logins()
        if not logins:
            return False
        if self._has_tracking_label(issue):
            return True
        author_raw = issue.get("author")
        author = (author_raw.get("login") if isinstance(author_raw, dict)
                  else str(author_raw or ""))
        return self._is_swarm_login(author)

    async def _settle_approval_waits(self, pairs: Any) -> None:
        """Close approval waits for approvals just recorded (#1048); best effort."""
        channel = self.channel
        settler = getattr(channel, "_settle_approval_waits", None) \
            if channel is not None else None
        if not callable(settler):
            return
        try:
            await settler(pairs)
        except Exception:                              # noqa: BLE001 - approval stands
            logger.warning("approvals: could not close approval waits", exc_info=True)

    async def _closed_parents(self, store: Any, repo: str,
                              numbers: Sequence[int],
                              cache: Optional[Dict[int, bool]] = None) -> List[int]:
        """Parent issue numbers that are approved in *store* but closed on GitHub."""
        from swarmly.state import approvals as approvals_mod
        item_meta = getattr(self.client, "item_meta", None)
        if not callable(item_meta) or not numbers:
            return []
        closed: List[int] = []
        for pnum in numbers:
            try:
                num = int(pnum)
            except (TypeError, ValueError):
                continue
            if num <= 0 or not approvals_mod.is_approved(store, repo, num):
                continue
            if cache is not None and num in cache:
                if cache[num]:
                    closed.append(num)
                continue
            is_closed = False
            try:
                if inspect.iscoroutinefunction(item_meta):
                    meta = await item_meta(repo, num)
                else:
                    meta = await asyncio.to_thread(item_meta, repo, num)
                is_closed = (isinstance(meta, dict)
                             and str(meta.get("state") or "").strip().lower() == "closed")
            except Exception:                          # noqa: BLE001 - unreadable falls back to open
                is_closed = False
            if cache is not None:
                cache[num] = is_closed
            if is_closed:
                closed.append(num)
        return closed

    async def _record_inherited_approval(self, project: Any,
                                         raw: Dict[str, Any],
                                         *, parents: Optional[List[int]] = None) -> bool:
        """Record inherited approval for a swarm-authored item with an approved parent."""
        from swarmly.state import approvals as approvals_mod
        channel = self.channel
        store = getattr(getattr(channel, "state_link", None), "store", None) \
            if channel is not None else None
        if store is None or not getattr(store, "ready", False):
            return False
        repo = str(getattr(project, "repo", "") or "").strip()
        try:
            number = int(raw.get("number"))
        except (TypeError, ValueError):
            return False
        if not repo or number <= 0:
            return False
        login = approvals_mod.author_login(raw)
        swarm_logins = set(self._swarm_logins())
        try:
            await approvals_mod.ensure_legacy_approvals(store)
        except Exception:                              # noqa: BLE001 - never fail a poll
            logger.warning("approvals: legacy snapshot failed", exc_info=True)
        numbers = (list(parents) if parents is not None
                   else approvals_mod.parent_refs(raw.get("body") or ""))
        closed_parents = await self._closed_parents(store, repo, numbers)
        parent = approvals_mod.inherits_approval(
            store, repo, number, body=raw.get("body") or "", author=login,
            swarm_logins=swarm_logins, parents=parents, closed_parents=closed_parents)
        key = f"{repo.lower()}#{parent}" if parent is not None else ""
        if not key:
            anchor = approvals_mod.find_topic_scope_anchor(
                store, repo, number, body=raw.get("body") or "", author=login,
                swarm_logins=swarm_logins, default_repo=repo)
            if anchor is None:
                return False
            key = f"{str(anchor[0]).lower()}#{int(anchor[1])}"
        try:
            ok = await approvals_mod.record_approval(
                store, repo, number, by=f"github:{login}", source="inherited",
                at=_utc(), inherited_from=key)
        except Exception:                              # noqa: BLE001 - never fail a poll
            logger.warning("approvals: could not record inherited approval for %s#%s",
                           repo, number, exc_info=True)
            return False
        if ok:
            await self._settle_approval_waits([(repo, number)])
        return ok

    async def _record_inherited_approvals(self, project: Any,
                                          raws: List[Dict[str, Any]]) -> int:
        """Record inherited approvals for a set of new items in one batched write (#1038)."""
        from swarmly.state import approvals as approvals_mod
        channel = self.channel
        store = getattr(getattr(channel, "state_link", None), "store", None) \
            if channel is not None else None
        if store is None or not getattr(store, "ready", False) or not raws:
            return 0
        repo = str(getattr(project, "repo", "") or "").strip()
        if not repo:
            return 0
        swarm_logins = set(self._swarm_logins())
        try:
            await approvals_mod.ensure_legacy_approvals(store)
        except Exception:                              # noqa: BLE001 - never fail a poll
            logger.warning("approvals: legacy snapshot failed", exc_info=True)
        requests: List[Dict[str, Any]] = []
        closed_cache: Dict[int, bool] = {}
        for raw in raws:
            try:
                number = int(raw.get("number"))
            except (TypeError, ValueError):
                continue
            if number <= 0:
                continue
            login = approvals_mod.author_login(raw)
            body = raw.get("body") or ""
            closed_parents = await self._closed_parents(
                store, repo, approvals_mod.parent_refs(body), cache=closed_cache)
            parent = approvals_mod.inherits_approval(
                store, repo, number, body=body, author=login,
                swarm_logins=swarm_logins, closed_parents=closed_parents)
            anchor_key = f"{repo.lower()}#{parent}" if parent is not None else ""
            if not anchor_key:
                anchor = approvals_mod.find_topic_scope_anchor(
                    store, repo, number, body=body, author=login,
                    swarm_logins=swarm_logins, default_repo=repo)
                if anchor is None:
                    continue
                anchor_key = f"{str(anchor[0]).lower()}#{int(anchor[1])}"
            requests.append({
                "repo": repo, "number": number, "by": f"github:{login}",
                "source": "inherited", "at": _utc(),
                "inherited_from": anchor_key,
            })
        if not requests:
            return 0
        try:
            outcomes = await approvals_mod.record_approvals(store, requests)
        except Exception:                              # noqa: BLE001 - never fail a poll
            logger.warning("approvals: could not record inherited approvals",
                           exc_info=True)
            return 0
        done = [(str(req["repo"]), int(req["number"]))
                for req, ok in zip(requests, outcomes) if ok]
        if done:
            await self._settle_approval_waits(done)
        return len(done)

    _PART_OF_NUM = re.compile(r"(?i)\bpart\s+of:?\s+#(\d+)\b")
    _BRANCH_ISSUE = re.compile(r"(?:^|/)(\d+)(?:-|_|$)")

    def _pr_issue_refs(self, raw: Dict[str, Any], repo: str = "") -> List[int]:
        """Issue numbers referenced by a PR's body (any wording) or branch name (#894).

        #1132: a body reference to any item already in a topic counts, whatever the
        wording (plain mention, tracked in, Fixes, ...); the branch fallback is routing
        only and never approves the PR.
        """
        from swarmly.state import approvals as approvals_mod
        body = str(raw.get("body") or "")
        seen = set()
        refs: List[int] = []
        for pattern in (self._CLOSES, self._PART_OF_NUM):
            for hit in pattern.findall(body):
                num = int(hit)
                if num > 0 and num not in seen:
                    seen.add(num)
                    refs.append(num)
        if repo:
            for _ref_repo, ref_num in approvals_mod.extract_item_refs(body, repo):
                num = int(ref_num)
                if num > 0 and num not in seen:
                    seen.add(num)
                    refs.append(num)
        if not refs:
            branch = str(raw.get("headRefName") or "")
            found = self._BRANCH_ISSUE.search(branch)
            if found:
                num = int(found.group(1))
                if num > 0:
                    refs.append(num)
        return refs

    def _is_swarm_pr_author(self, raw: Dict[str, Any]) -> bool:
        """Whether the PR author login is one of the swarm's own accounts (never reads body, #894)."""
        author_raw = raw.get("author")
        author = (author_raw.get("login") if isinstance(author_raw, dict)
                  else str(author_raw or "")).strip().lstrip("@").lower()
        return self._is_swarm_login(author)

    async def _route_new_pr(self, project: Any, raw: Dict[str, Any]) -> bool:
        """Route a new PR to its issue's linked topic without waking the home topic (#894).

        Returns True when the PR is already linked, routed to an existing issue topic (for
        swarm-authored PRs only), or authored by a swarm bot account.
        """
        try:
            pr_num = int(raw.get("number"))
        except (TypeError, ValueError):
            return False
        repo = str(getattr(project, "repo", "") or "")
        if repo and await self._linked_or_reopened_topic(repo, pr_num) is not None:
            return True
        if not self._is_swarm_pr_author(raw):
            return False
        if repo and self.channel is not None:
            for issue_num in self._pr_issue_refs(raw, repo):
                target = await self._linked_or_reopened_topic(repo, issue_num)
                if target is None or target[1] is None:
                    continue
                await self._record_inherited_approval(project, raw)
                state_link = getattr(self.channel, "state_link", None)
                store = getattr(state_link, "store", None)
                if store is not None and getattr(store, "ready", False):
                    from swarmly.state import approvals as approvals_mod
                    if not approvals_mod.is_approved(store, repo, pr_num):
                        continue
                chat_id, thread_id = target
                title = safe_title(raw.get("title") or "")
                url = str(raw.get("url") or "")
                linker = getattr(state_link, "link_pr", None)
                if callable(linker):
                    try:
                        res = linker(thread_id, repo, pr_num, title=title, url=url,
                                     issue=issue_num)
                        if inspect.isawaitable(res):
                            await res
                    except Exception:                  # noqa: BLE001 - notice still posts
                        logger.warning("monitoring: could not link PR %s#%s in topic %s",
                                       repo, pr_num, thread_id, exc_info=True)
                send = getattr(self.channel, "send", None)
                if callable(send):
                    label = f"PR #{pr_num}" + (f" ({title})" if title else "")
                    try:
                        await send(
                            f"🔗 {label} linked here (references #{issue_num}).",
                            chat_id=chat_id, thread_id=thread_id,
                            silent=True, notice=True,
                        )
                    except Exception:                  # noqa: BLE001 - never fail a poll
                        logger.warning("monitoring: could not notify topic %s of PR %s#%s",
                                       thread_id, repo, pr_num, exc_info=True)
                return True
        return True

    async def _monitor_lists(self, project: Any) -> Tuple[Optional[List[Dict[str, Any]]],
                                                           Optional[List[Dict[str, Any]]]]:
        repo = str(project.repo or "")
        issues = await self._list_open(repo, ("open_issues", "list_open_issues"))
        prs = await self._list_open(repo, ("open_prs", "list_open_prs"))
        if issues is None or prs is None:
            return None, None
        return issues, prs

    @staticmethod
    def _item_details(raw: Dict[str, Any], kind: str) -> Optional[Tuple[str, str, str]]:
        """``(token, card item, event line)`` for one open issue/PR."""
        try:
            number = int(raw.get("number"))
        except (TypeError, ValueError):
            return None
        if number <= 0:
            return None
        # #827 security: anyone with issue/PR access controls this title. It is inert
        # data here: one line, capped, neutralised before it reaches a wake/card/brief.
        title = safe_title(raw.get("title") or "")
        kind_word = "issue" if kind == "issue" else "PR"
        label = f"#{number}" + (f" {title}" if title else "")
        token = f"{kind}:{number}"
        event = f"#{number} {title} ({kind_word})".replace("  ", " ").strip()
        return token, label, event

    def _approval_card_text(self, project: Any, events: List[str]) -> str:
        repo = str(getattr(project, "repo", "") or "")
        return (f"{len(events)} new GitHub item(s) in {project.key} ({repo}) need the "
                f"admin's approval:\n{fenced_titles(events)}\n"
                "Nothing is linked or assigned until the admin taps Approve.")

    def _has_tracking_label(self, issue: Dict[str, Any]) -> bool:
        label = str(getattr(self.config.github, "tracking_label", "") or "").strip().lower()
        if not label:
            return False
        for item in issue.get("labels") or []:
            name = (item.get("name") if isinstance(item, dict) else str(item or ""))
            if str(name or "").strip().lower() == label:
                return True
        return False

    def _item_approved(self, repo: str, number: int) -> bool:
        from swarmly.state import approvals as approvals_mod
        channel = self.channel
        store = getattr(getattr(channel, "state_link", None), "store", None) \
            if channel is not None else None
        if store is None or not getattr(store, "ready", False):
            return False
        try:
            return bool(approvals_mod.is_approved(store, repo, int(number)))
        except Exception:                          # noqa: BLE001 - a lookup never kills a poll
            return False

    async def _post_info_only(self, chat_id: int, thread_id: Optional[int],
                              text: str) -> bool:
        """Post a GitHub comment/notification as information only -- no model turn."""
        if self.channel is None:
            return True      # standalone poll: nowhere to post, but the event is handled
        send = getattr(self.channel, "send", None)
        if not callable(send):
            return False
        body = "ℹ️ Information only (no turn) — " + str(text or "")
        try:
            await send(body, chat_id=chat_id, thread_id=thread_id, notice=True,
                       address_peers=False)
            return True
        except Exception:                          # noqa: BLE001 - a notice never fails a poll
            logger.warning("github: could not post an information-only notice", exc_info=True)
            return False

    def _monitor_text(self, project: Any, events: List[str], *, digest: bool) -> str:
        repo = str(project.repo or "")
        lead = (f"GitHub monitoring digest for {project.key} ({repo})" if digest
                else f"GitHub monitoring for {project.key} ({repo})")
        return (f"{lead}: new events.\n{fenced_titles(events)}\n"
                "Triage these items and assign them to the swarm as needed; do not open a "
                "topic on your own.")

    @staticmethod
    def _new_items_text(project: Any, events: List[str]) -> str:
        numbers = []
        import re as _re
        for event in events:
            found = _re.match(r"#(\d+)", str(event))
            if found:
                numbers.append(f"#{found.group(1)}")
        if not numbers:
            numbers = [str(event) for event in events]
        if all("(issue)" in str(event) for event in events):
            label = "new issue" if len(events) == 1 else "new issues"
        elif all("(PR)" in str(event) for event in events):
            label = "new PR" if len(events) == 1 else "new PRs"
        else:
            label = "new item" if len(events) == 1 else "new items"
        return (f"{len(events)} {label} in {project.key}: "
                + ", ".join(numbers) + ".\n\n" + fenced_titles(events))

    async def _post_monitor_card(self, project: Any, kind: str, *, items: List[str],
                                 text: str, issue_count: int = 0, pr_count: int = 0,
                                 chat_id: Optional[int] = None,
                                 thread_id: Optional[int] = None,
                                 outcome: GitHubPollOutcome,
                                 approve_all: bool = False) -> bool:
        """Post one monitoring card through the channel (or a plain notice fallback)."""
        if self.channel is None:
            return False
        home = int(self.config.identity.home_channel_id or 0)
        chat = int(chat_id if chat_id is not None else home)
        if not chat:
            return False
        hook = getattr(type(self.channel), "post_monitoring_card", None)
        if callable(hook):
            try:
                kwargs = dict(
                    project=project, kind=kind, items=list(items),
                    issue_count=int(issue_count), pr_count=int(pr_count),
                    repo=str(project.repo or ""), text=text,
                    chat_id=chat, thread_id=thread_id)
                # Keep the call signature backward-compatible for custom channel
                # stand-ins that predate #1071's Approve all flag.
                if approve_all:
                    kwargs["approve_all"] = True
                await self.channel.post_monitoring_card(**kwargs)
                outcome.monitor_cards += 1
                return True
            except Exception:                          # noqa: BLE001 - fall back to a notice
                logger.warning("monitoring: could not post the %s card", kind, exc_info=True)
        send = getattr(self.channel, "send", None)
        if not callable(send):
            return False
        labels = ("[Approve] [Dismiss]" if kind == "approval"
                  else ("[Open topic] [Dismiss]" if kind == "monitor"
                        else "[Triage backlog] [Ignore]"))
        try:
            await send(f"{text}\n{labels}", chat_id=chat, thread_id=thread_id, notice=True)
            outcome.monitor_cards += 1
            return True
        except Exception:                              # noqa: BLE001 - a card never fails a poll
            logger.warning("monitoring: could not post the %s notice", kind, exc_info=True)
            return False

    async def _run_monitor_wake(self, project: Any, router: Optional[ProjectRouter],
                                chat_id: int, thread_id: Optional[int], text: str,
                                outcome: GitHubPollOutcome) -> bool:
        from swarmly.telegram.topics import context_block_reason, context_for
        blocked = context_block_reason(
            chat_id, thread_id, self.config.identity.home_channel_id)
        if blocked:
            outcome.errors.append(f"monitoring for {project.key}: refused: {blocked}")
            return False
        incoming = IncomingMessage(
            text=text, author_alias="GitHub",
            context_id=context_for(chat_id, thread_id,
                                   self.config.identity.home_channel_id),
            project=str(project.key), project_repo=str(project.repo or ""))
        try:
            reply = await self._deliver(project, incoming, chat_id, thread_id, router)
        except Exception as exc:                       # noqa: BLE001 - a poll must survive
            outcome.errors.append(f"monitoring for {project.key}: {exc}")
            logger.exception("monitoring wake for %s failed", project.key)
            return False
        if not getattr(reply, "ok", True):
            outcome.errors.append(
                f"monitoring for {project.key}: turn did not complete "
                f"({getattr(reply, 'error', '') or 'no reason given'})")
            return False
        return True

    def _is_tracking_issue_raw(self, raw: Dict[str, Any]) -> bool:
        """Whether *raw* is a tracking issue: labelled, or a body with a task list (#1071)."""
        if self._has_tracking_label(raw):
            return True
        try:
            from swarmly.telegram.tracking import is_tracking_body
            return is_tracking_body(str(raw.get("body") or ""),
                                    int(raw.get("number") or 0))
        except Exception:                          # noqa: BLE001 - unknown is not tracking
            return False

    async def _poll_monitoring(self, project: Any, router: Optional[ProjectRouter],
                               outcome: GitHubPollOutcome) -> None:
        pkey = str(project.key)
        issues, prs = await self._monitor_lists(project)
        if issues is None or prs is None:
            outcome.errors.append(f"monitoring {project.repo}: could not list open items")
            return
        issue_details = []
        for raw in issues:
            detail = self._item_details(raw, "issue")
            if detail:
                issue_details.append((detail, raw))
        pr_details = []
        for raw in prs:
            detail = self._item_details(raw, "pr")
            if detail:
                pr_details.append((detail, raw))
        all_tokens = sorted([d[0][0] for d in issue_details] +
                            [d[0][0] for d in pr_details])
        # #967: swarm-authored children inherit an approved parent's approval through Part of
        # / Closes, decided by the author login (never a body signature). Record it before
        # any new item is triaged so a coordinator linking it is not refused.
        await self._record_inherited_approvals(
            project, [raw for _detail, raw in issue_details + pr_details])
        baseline = self.state.monitor_baseline.get(pkey)
        if baseline is None:
            self.state.monitor_baseline[pkey] = {
                "at": _utc(), "issues": sorted(d[0][0] for d in issue_details),
                "prs": sorted(d[0][0] for d in pr_details)}
            self.state.monitor_seen[pkey] = all_tokens
            self.state.monitor_pending.pop(pkey, None)
            if issue_details or pr_details:
                open_items = [d[0][1] for d in issue_details] + [d[0][1] for d in pr_details]
                text = (f"{project.key} has {len(issue_details)} open issues and "
                        f"{len(pr_details)} open PRs.\n\n" + fenced_titles(open_items))
                home = self._home_place(project)
                await self._post_monitor_card(
                    project, "backlog", items=open_items, issue_count=len(issue_details),
                    pr_count=len(pr_details), text=text,
                    chat_id=(home[0] if home else self.config.identity.home_channel_id),
                    thread_id=(home[1] if home else None), outcome=outcome)
            return
        seen = set(self.state.monitor_seen.get(pkey) or [])
        current = set(all_tokens)
        new_tokens = [token for token in all_tokens if token not in seen]
        if new_tokens:
            self.state.monitor_seen[pkey] = sorted(seen | current)
        repo = str(getattr(project, "repo", "") or "")
        card_events: List[str] = []
        card_has_tracking = False
        for detail, raw in issue_details:
            token, card_item, event = detail
            if token not in new_tokens:
                continue
            try:
                number = int(raw.get("number"))
            except (TypeError, ValueError):
                continue
            if self._linked_topic(repo, number) is not None:
                continue
            # #1014: a tracking issue with no approved parent needs the card too, so every
            # unapproved item can be approved.  Approved items (including inherited ones)
            # are skipped below.
            if self._item_approved(repo, number):
                continue
            card_events.append(event)
            if self._is_tracking_issue_raw(raw):
                card_has_tracking = True
        from swarmly.state import approvals as approvals_mod
        for detail, raw in pr_details:
            token, card_item, event = detail
            if token not in new_tokens:
                continue
            try:
                number = int(raw.get("number"))
            except (TypeError, ValueError):
                continue
            if await self._linked_or_reopened_topic(repo, number) is not None:
                continue
            if self._is_swarm_pr_author(raw):
                # #894/#886: reopen a closed linked parent first, so a body Part of/Closes
                # reference can inherit the approved parent's approval before the card.
                for p_repo, parent in approvals_mod.extract_item_refs(
                        raw.get("body") or "", repo):
                    if str(p_repo).strip().lower() == str(repo).strip().lower():
                        await self._linked_or_reopened_topic(repo, int(parent))
                await self._record_inherited_approval(project, raw)
                if self._item_approved(repo, number):
                    await self._route_new_pr(project, raw)
                    continue
            elif self._item_approved(repo, number):
                continue
            card_events.append(event)
        pending = list(self.state.monitor_pending.get(pkey) or [])
        if not card_events and not pending:
            return
        events = pending + [e for e in card_events if e not in pending]
        home = self._home_place(project)
        chat = home[0] if home else int(self.config.identity.home_channel_id or 0)
        thread = home[1] if home else None
        if not chat:
            self.state.monitor_pending[pkey] = events
            return
        text = self._approval_card_text(project, events)
        ok = await self._post_monitor_card(
            project, "approval", items=events, text=text,
            chat_id=chat, thread_id=thread, outcome=outcome,
            approve_all=card_has_tracking)
        if ok:
            self.state.monitor_pending.pop(pkey, None)
        else:
            self.state.monitor_pending[pkey] = events

    async def poll_once(self) -> GitHubPollOutcome:
        """Execute one polling pass across all enabled projects."""
        outcome = GitHubPollOutcome()
        if not self.config.github or self.config.github.poll_minutes == 0:
            logger.debug("github watcher disabled or poll_minutes=0")
            return outcome
        projects = self._effective_projects()
        active_projects: Dict[str, Any] = {}
        for pkey, proj in projects.items():
            repo = str(getattr(proj, "repo", "") or "").strip()
            monitored = bool(getattr(proj, "monitoring", True))
            members = project_members(None, getattr(proj, "members", None))
            if not getattr(proj, "enabled", True) or not repo or not monitored or not members:
                # #827 / #531: off, no members (baseline waits for its first member), or
                # disabled: skip the repo entirely and forget its baseline so turning it on
                # starts a fresh baseline.
                self._clear_monitor_state(pkey)
                continue
            active_projects[pkey] = proj
        for stale in set(self.state.monitor_baseline) | set(self.state.monitor_seen) \
                | set(self.state.monitor_pending) | set(self.state.monitor_turns) \
                | set(self.state.comment_pending) | set(self.state.comment_turns):
            if stale not in projects:
                self._clear_monitor_state(stale)
        if not active_projects:
            logger.debug("no monitored projects with agents and a repo; github watcher has "
                         "no repos to poll")

        if not self._may_poll():
            # #83: the shared GitHub login is read by exactly one bot -- the one the bus lease
            # names. A peer that polled too would handle the same notification twice, and would
            # keep polling after a successor took over. A watcher with no channel is the
            # standalone `gh-poll --once` path, which is the only reader by construction.
            logger.info("github: not the coordinator on the bus; skipping this poll")
            return outcome

        store = getattr(getattr(self.channel, "state_link", None), "store", None) \
            if self.channel is not None else None
        if store is not None and getattr(store, "ready", False):
            try:
                from swarmly.state import approvals as approvals_mod
                await approvals_mod.ensure_legacy_approvals(store)
            except Exception:                              # noqa: BLE001 - never fail a poll
                logger.warning("approvals: legacy snapshot failed", exc_info=True)
        login = (self.config.github.login or "").strip().lower()
        router = (
            self.channel.router
            if self.channel is not None and isinstance(getattr(self.channel, "router", None), ProjectRouter)
            else ProjectRouter(list(projects.values()), self.config.identity.home_channel_id)
        )

        for pkey, project in active_projects.items():
            repo = project.repo
            outcome.polled_repos.append(repo)
            # #943: a queued comment batch gets the first free comment slot of this poll.
            await self._drain_comment_pending(project, outcome)
            # #827 / #531: baseline or compare the repo's open issues/PRs, and wake/card on
            # only the events after the baseline.
            await self._poll_monitoring(project, router, outcome)
            # CI on the repo itself, before and apart from the notifications: a failed
            # notification fetch must not also blind the swarm to finished runs.
            await self._poll_repo_ci(project, router, outcome)
            await self._check_new_prs(project, router, outcome)
            try:
                notifs = await self._gh(self.client.notifications, repo=repo)
            except GitHubError as exc:
                # Not "nothing to do": a logged-out or missing gh would otherwise hide every
                # missed ping behind a quiet, successful-looking poll. Direct comment polling
                # and tracking-close still run below.
                outcome.errors.append(f"{repo}: {exc}")
                notifs = []
            outcome.notifications_seen += len(notifs)

            # A round ends when its tracking issue closes (issue #25). Closing sends no
            # notification, so the poller watches the labelled open issues and wakes the
            # coordinator in the topic the registry links to the issue (#866), or the
            # project's home topic when none links it.
            await self._wake_on_tracking_close(project, outcome, router)

            for notif in notifs:
                if self.state.is_processed(notif.id, notif.updated_at,
                                           refire=notif.reason in REFIRE_REASONS):
                    continue
                if self.state.backing_off(notif.id):
                    # A failed turn waits out its window: retried later, not every poll.
                    logger.debug("notification %s is backing off after a failed turn", notif.id)
                    outcome.turns_skipped += 1
                    continue

                num = notif.number
                # Issue #87: a backlog is not news. A fresh start (first enable, a rebuilt
                # state file, a poller that was down) sees every unread notification at once,
                # and answering a three-day-old run in the group told the swarm about the past.
                if self._in_backlog(notif):
                    self.state.mark_processed(notif.id, notif.updated_at)
                    if self.config.github.mark_read:
                        await self._gh(self.client.mark_notification_read, notif.id)
                    outcome.backlog_skipped += 1
                    logger.info("notification %s is older than github.backlog_hours: marked "
                                "read without a turn", notif.id)
                    continue

                # Resolve user and context snippet
                user = "a contributor"
                snippet = notif.subject_title
                last_comment = None
                if notif.subject_type == "PullRequest" and num is not None:
                    pr = await self._gh(self.client.pr_view, repo, num)
                    if pr:
                        # #87 review: the *actor* is whoever spoke last, not the PR's author.
                        # Taking the author quieted a person's comment on a swarm-opened PR --
                        # the author was the bot, so the reply it owed was never written.
                        last_comment = pr.comments[-1] if pr.comments else None
                        actor = (last_comment.author if last_comment and last_comment.author
                                 else "") or pr.author
                        user = actor or "a contributor"
                        said = last_comment.body if last_comment and last_comment.body else ""
                        snippet = said or pr.title or snippet
                elif num is not None:
                    issue = await self._gh(self.client.issue_view, repo, num)
                    if issue:
                        if issue.comments:
                            last_comment = issue.comments[-1]
                            user = last_comment.author or issue.author or "a contributor"
                            snippet = last_comment.body or ""
                        else:
                            user = issue.author or "a contributor"
                            snippet = issue.body if issue.body else issue.title

                # #875: de-duplication is by event -- the notification's id/updated_at (above),
                # or the comment identity shared with the direct comment poll below.
                comment_driven = str(notif.reason or "").strip().lower() in COMMENT_REASONS
                fingerprint = ""
                if num is not None and last_comment is not None and comment_driven:
                    fingerprint = comment_fingerprint(
                        repo, num, getattr(last_comment, "author", ""),
                        getattr(last_comment, "created_at", ""),
                        getattr(last_comment, "body", ""))
                    if self.state.comment_key_seen(fingerprint):
                        self.state.mark_processed(notif.id, notif.updated_at)
                        if self.config.github.mark_read:
                            await self._gh(self.client.mark_notification_read, notif.id)
                        outcome.turns_skipped += 1
                        logger.info("notification %s duplicates the comment already delivered "
                                    "for %s#%s", notif.id, repo, num)
                        continue
                if comment_driven and self._pending_comment(
                        pkey, key=f"notification:{notif.id}:{notif.updated_at}",
                        fingerprint=fingerprint) is not None:
                    logger.debug("notification %s is waiting in the comment digest", notif.id)
                    continue

                # The one routing function (#866/#875): explicit repo-scoped registry link,
                # else the project's home topic, else General -- never the first topic.
                place = await self._event_place(project, repo, num)
                chat_id, thread_id = place

                # Issue #87: a bot's own machinery -- a CI run, a workflow -- and a bot's own
                # activity never open a turn. One short line in the item's topic says what it
                # was, if the topic is there to say it in; the facts themselves land on the CI
                # watches and the round state, which read the repo, not the notification.
                quiet = self._quiet_reason(notif, user)
                if quiet:
                    self.state.mark_processed(notif.id, notif.updated_at)
                    if self.config.github.mark_read:
                        await self._gh(self.client.mark_notification_read, notif.id)
                    outcome.quiet_skipped += 1
                    said = f"GitHub: {repo}#{num} — {quiet}; nothing to answer."
                    link = self._item_link(repo, num, notif.subject_type)
                    if link:
                        said += f"\n{link}"
                    await self._quiet_notice(chat_id, thread_id, said)
                    logger.info("notification %s: %s; posted one line, no turn", notif.id, quiet)
                    continue

                # Frame turn message; every snippet/comment excerpt is untrusted data (#942).
                if notif.reason == "review_requested":
                    turn_text = f"GitHub review requested on {repo}#{num} by {user}"
                elif notif.reason == "assign":
                    turn_text = f"GitHub assignment: {repo}#{num} by {user}"
                elif notif.reason in ("mention", "team_mention"):
                    turn_text = (f"GitHub notification: {user} mentioned you on "
                                 f"{repo}#{num}:\n{fenced_excerpt(snippet)}")
                else:
                    turn_text = (f"GitHub notification ({notif.reason}): {user} on "
                                 f"{repo}#{num}:\n{fenced_excerpt(snippet)}")
                link = self._item_link(repo, num, notif.subject_type)
                if link:
                    turn_text += f"\n{link}"

                # The topic explicitly linked to this repo and number gets the notice, else
                # the project's home topic, else General (#866/#875/#886). Comments and
                # notifications are information only and never start a model turn (#967).
                turn_chat, turn_thread = place
                try:
                    ctx_ok = await self._run_turn_precheck(turn_chat, turn_thread,
                                                           notif, outcome)
                    if not ctx_ok:
                        continue
                    ok = await self._post_info_only(turn_chat, turn_thread, turn_text)
                    if not ok:
                        outcome.errors.append(
                            f"notification {notif.id}: could not post information notice")
                        continue
                    self.state.mark_processed(notif.id, notif.updated_at)
                    if fingerprint:
                        self.state.mark_comment_key(fingerprint, notif.updated_at)
                    if self.config.github.mark_read:
                        await self._gh(self.client.mark_notification_read, notif.id)
                    outcome.delivered_topics.append((turn_chat, turn_thread))
                    logger.info("notification %s posted as information only in %s/%s",
                                notif.id, turn_chat, turn_thread)
                except Exception as exc:
                    outcome.errors.append(f"notification {notif.id}: {exc}")
                    logger.exception("failed to process notification %s: %s", notif.id, exc)

            # #875: read issue/PR comments directly as well, so a comment on an unsubscribed
            # thread still reaches the topic the registry links (or the home topic).
            await self._poll_comments(project, router, outcome)

        # Issue #24: the same poll carries the CI wakes for the PRs this agent waits on --
        # even when every project is unmonitored or has no members (#827): those watches
        # belong to work the swarm already took on.
        await self._poll_ci_watches(outcome, router)

        self.state.last_poll = _utc()
        self.state.save(self.state_path)
        return outcome

    # ----------------------------------------------------------------------------------
    # Turns, and the CI wake that uses them (issue #24)
    # ----------------------------------------------------------------------------------
    # -- what is not news (#87) ---------------------------------------------------------
    def _stamp(self, text: str) -> Optional[float]:
        """An ISO-8601 notification stamp as an epoch, or ``None`` when it will not parse."""
        raw = str(text or "").strip()
        if not raw:
            return None
        try:
            return datetime.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            return None

    def _in_backlog(self, notif: Notification, *, now: Optional[float] = None) -> bool:
        """Whether this notification is older than ``github.backlog_hours`` (#87).

        A poller that starts fresh -- first enable, a rebuilt state file, a day offline -- sees
        every unread notification at once, and each one used to become a chat reply about
        something that happened days ago. Past the window it is marked read without a turn:
        the item's own state is on GitHub, and the CI watches (#24) read current facts rather
        than notifications. ``0`` turns the rule off. An unparseable stamp is not made young:
        it is left to the old path rather than dropped on a guess.
        """
        hours = float(getattr(self.config.github, "backlog_hours", 0) or 0)
        if hours <= 0:
            return False
        then = self._stamp(notif.updated_at)
        if then is None:
            return False
        moment = time.time() if now is None else float(now)
        return moment - then > hours * 3600.0

    def _swarm_names(self) -> set:
        """Every name this swarm's own bots answer to, lower case, ``@`` stripped (#87)."""
        names = {str(self.config.identity.alias or "").strip().lstrip("@").lower(),
                 str(self.config.identity.name or "").strip().lstrip("@").lower()}
        if self.config.github is not None:
            names.add(str(self.config.github.login or "").strip().lstrip("@").lower())
        for alias, target in (getattr(self.config, "peers", {}) or {}).items():
            names.add(str(alias or "").strip().lstrip("@").lower())
            names.add(str(target or "").strip().lstrip("@").lower())
        return {name for name in names if name}

    def _quiet_reason(self, notif: Notification, actor: str) -> str:
        """Why this notification must not become a turn, or ``""`` when it may (#87).

        Two answers: it is CI or a workflow (the CI watches own those facts, and the run has no
        author to answer), or its actor is one of the swarm's own bots (one bot does not open a
        turn to discuss what another bot just did).
        """
        if str(notif.reason or "").strip().lower() in CI_REASONS:
            return "a CI run"
        if str(notif.subject_type or "").strip() in CI_SUBJECTS:
            return "a CI run"
        who = str(actor or "").strip().lstrip("@").lower()
        if who and who in self._swarm_names():
            return f"{actor} is one of the swarm's bots"
        return ""

    async def _quiet_notice(self, chat_id: int, thread_id: Optional[int],
                            text: str) -> None:
        """One short line in the topic that owns the item, never a turn (#64, #87)."""
        if self.channel is None:
            return                           # the CLI path has nowhere to say it
        try:
            await self.channel.send(text, chat_id=chat_id, thread_id=thread_id,
                                    notice=True, address_peers=False)
        except Exception:                           # noqa: BLE001 - a notice never fails a poll
            logger.warning("github: could not post the status notice", exc_info=True)

    def _refused_topic(self, chat_id: int, thread_id: Optional[int]) -> Optional[str]:
        """Why a turn in this topic has no safe context id, or ``None`` when it has one.

        Both turn sources -- the notification backstop and the CI wake -- ask this, so
        neither can route a bound topic's work into the shared General session.
        """
        from swarmly.telegram.topics import context_block_reason
        return context_block_reason(chat_id, thread_id, self.config.identity.home_channel_id)

    async def _run_turn_precheck(self, chat_id: int, thread_id: Optional[int],
                                 notif: Notification, outcome: GitHubPollOutcome) -> bool:
        """Refuse a turn that has no context id, loudly and not forever (issue #22 review):
        it would fall into the shared General session and mix another group's work into it."""
        blocked = self._refused_topic(chat_id, thread_id)
        if not blocked:
            return True
        self.state.mark_processed(notif.id, notif.updated_at)
        if self.config.github.mark_read:
            await self._gh(self.client.mark_notification_read, notif.id)
        outcome.errors.append(f"notification {notif.id}: refused: {blocked}")
        logger.error("notification %s refused: %s", notif.id, blocked)
        return False

    async def _run_turn(self, project: Optional[Any], chat_id: int, thread_id: Optional[int],
                        text: str, *, review: bool = False) -> Any:
        """Run one adapter turn and post its reply where the work lives.

        The turn is admitted exactly like a chat turn (the topic's lock and a parallel-turn
        slot), so neither the notification backstop nor a CI wake can put two turns into one
        checkout at once.
        """
        from swarmly.telegram.topics import context_for
        ctx = context_for(chat_id, thread_id, self.config.identity.home_channel_id)
        incoming = IncomingMessage(
            text=text,
            author_alias="GitHub",
            context_id=ctx,
            project=getattr(project, "key", None) if project is not None else None,
            project_repo=getattr(project, "repo", None) if project is not None else None,
            review=bool(review),
            timeout_seconds=(self._review_timeout() if review else None),
        )
        # One delivery path for every GitHub-driven turn (#24, #25): _deliver holds the topic's
        # turn lock and posts the reply, and the CLI path has no topic to post into.
        return await self._deliver(project, incoming, chat_id, thread_id, self._router,
                                   review=bool(review))

    def _owed_head_target(self, repo: str, checks: PRChecks,
                          default: Tuple[int, Optional[int]]) -> Optional[Tuple[int, Optional[int]]]:
        """Where an open owed row on this head wants its CI wake, or None (#655).

        The channel owns the table; a head no open row names keeps the poll's baseline rule.
        ``default`` is used when the row names no discussion this transport can place.
        """
        if checks.state == "pending":
            return None
        probe = getattr(self.channel, "owed_head_wake", None)
        if not callable(probe):
            return None
        try:
            found = probe(repo, checks.number, checks.head_sha, default)
        except Exception:                                  # noqa: BLE001 - a poll must survive
            logger.warning("repo CI: the owed-row probe failed for %s#%s", repo,
                           checks.number, exc_info=True)
            return None
        if isinstance(found, tuple) and len(found) == 2:
            return (int(found[0]), found[1])
        return None

    def _settle_owed_ci(self, repo: str, checks: PRChecks) -> None:
        """A finished check run closes the ``ci`` row waiting on that head (#853).

        The GitHub poll is what sees the result -- success or failure -- so it hands the fact
        to the channel's table before the baseline rule can swallow a first-seen terminal head.
        A channel that has no owed table (the standalone CLI, or a test double) is left alone.
        """
        if not getattr(checks, "terminal", False):
            return
        settle = getattr(self.channel, "owed_settle_ci_result", None)
        if not callable(settle):
            return
        try:
            settle(repo=repo, number=int(checks.number), head=str(checks.head_sha or ""),
                   verdict=str(checks.state or ""))
        except Exception:                                  # noqa: BLE001 - a poll must survive
            logger.warning("owed: CI result for %s#%s could not close its row", repo,
                           checks.number, exc_info=True)

    async def _poll_repo_ci(self, project: Any, router: Optional[ProjectRouter],
                            outcome: GitHubPollOutcome) -> None:
        """Every open PR of the project's repo, every poll: a run that finishes wakes the
        coordinator once, in the topic already about that PR (admin, 23 Oct).

        What is watched comes from GitHub, never from a model: live, round 5.5, the last merge
        waited an hour because no reply had named the PR the way the per-PR watch needed. The
        poll runs on the lease holder only (``poll_once`` returns early elsewhere), so the
        bot it wakes *is* the coordinator, and a successor after a failover takes it over.

        A wake needs a run this poll **saw running**: ``reported`` keeps ``<sha>:pending`` for
        a head in flight, and only a later ``<sha>:success``/``failure`` wakes. A PR already
        finished when it is first seen (a restart, the first poll after a deploy) is recorded
        and wakes nobody, so turning this on cannot flood the coordinator with old results.
        """
        github = self.config.github
        if github is None or not getattr(github, "watch_repo_ci", True):
            return
        repo = str(getattr(project, "repo", "") or "")
        if not repo:
            return
        lister = getattr(self.client, "open_pr_checks", None)
        if not callable(lister):
            return                                        # a client that cannot list PRs
        try:
            found = await self._gh(lister, repo)
        except Exception as exc:                          # a poll must never die on CI
            outcome.errors.append(f"repo CI {repo}: {exc}")
            logger.warning("repo CI %s could not be polled: %s", repo, exc)
            return
        if found is None:
            return
        self._router = router
        self.ci_state.merge_from(self.ci_state_path)
        home = self._home_place(project)
        default = home if home is not None else (
            int(self.config.identity.home_channel_id or 0), None)
        wakes: List[Tuple[Dict[str, Any], PRChecks]] = []
        changed = False
        for checks in found:
            if not checks.head_sha:
                continue
            # #853: any terminal result is the fact a WAIT ci row waits for -- before the
            # baseline rule below can record it quietly and move on.
            self._settle_owed_ci(repo, checks)
            key = _ci_key(repo, checks.number)
            revision = f"{checks.head_sha}:{checks.state}"
            before = self.ci_state.reported_result(key)
            if before == revision:
                continue
            # #655: a head first seen terminal is baselined so a restart does not replay old
            # results -- unless an open owed row names this head. Then the result is news for
            # the bot waiting on it, and one wake is due (the row's own discussion).
            owed = self._owed_head_target(repo, checks, default)
            if owed is None and (checks.state == "pending"
                                 or before != f"{checks.head_sha}:pending"):
                self.ci_state.mark_reported(key, revision)
                changed = True
                outcome.ci_watched += 1
                continue                                  # in flight, or never seen running
            where = owed if owed is not None else default
            if owed is None:
                linked = await self._linked_or_reopened_topic(repo, checks.number)
                if linked is None:
                    # No work topic is linked to this PR, so it is not the swarm's work: a
                    # PR the admin or another tool pushed to the same repo. Waking the
                    # coordinator on it started an unasked review round (live, 5 Dec:
                    # #525, the admin's own PR, was dispatched to Codex and Antigravity
                    # from a closed test topic, and every new head woke it again).
                    # Nothing is recorded: the run stays "seen running", so a topic linked
                    # later still gets this head's wake, and an agent's own per-PR watch
                    # (the same key) is left as it was.
                    logger.debug("repo CI: %s#%s finished but no topic is linked to it; "
                                 "not waking the coordinator", repo, checks.number)
                    continue
                where = linked
            self.ci_state.mark_reported(key, revision)
            changed = True
            outcome.ci_watched += 1
            self.ci_state.drop(key)                       # one wake: the per-PR watch is spent
            wakes.append(({"repo": repo, "number": checks.number, "chat_id": where[0],
                           "thread_id": where[1], "project": project.key}, checks))
        if changed:
            self._save_ci_state({_ci_key(repo, c.number) for _w, c in wakes})  # before turns
        for watch, checks in wakes:
            await self._wake_on_ci(watch, checks, outcome, router)

    #: A PR's body must name the issue it closes.
    _CLOSES = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)")
    #: ...or the larger issue it is one step of: a phase PR must not close the whole roadmap
    #: issue (live, 25 Oct: #298, "Part of #260", was flagged). One issue may have several.
    #: A line of its own, so "as part of #120" in passing does not count.
    _PART_OF = re.compile(r"(?im)^[\s>*_#-]*(?:\d+[.)]\s*)?part\s+of:?\s+#\d+\b")
    #: Test removal and skipping a PR adds (unified diff lines).
    _TEST_REMOVED = re.compile(r"^-\s*(?:async\s+)?def\s+test_", re.M)
    _TEST_ADDED = re.compile(r"^\+\s*(?:async\s+)?def\s+test_", re.M)
    _SKIP_ADDED = re.compile(r"^\+.*(?:@unittest\.skip|@pytest\.mark\.skip|\.skipTest\()", re.M)
    _RED_HEADING = re.compile(
        r"(?im)^[ \t]*(?:#+[ \t]*)?(?:\*\*[ \t]*Red\b[ \t]*:?[ \t]*\*\*|\*\*Red\*\*[ \t]*:?|Red\b[ \t]*:?)[ \t]*$")
    _RED_INLINE = re.compile(
        r"(?im)^[ \t]*(?:#+[ \t]*)?(?:\*\*[ \t]*Red\b[ \t]*:[ \t]*\*\*|\*\*Red\*\*[ \t]*:|Red\b[ \t]*:)[ \t]*(.+)$")
    _NO_RED_REASON = re.compile(
        r"(?im)^[ \t]*(?:#+[ \t]*)?(?:\*\*)?(?:No[ \t]*-?[ \t]*red|Red[ \t]*(?:exempt|skipped))\b"
        r"(?:\*\*)?[ \t]*:[ \t]*(.+)$")
    _NA_OR_NONE = re.compile(r"(?i)^(?:n/?a|none)\b(.*)$")
    _NEXT_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")

    @classmethod
    def _has_red_or_reason(cls, body: str) -> bool:
        """Whether *body* includes a non-empty ``Red:`` block or a stated no-red reason (#546)."""
        text = str(body or "")
        for match in cls._NO_RED_REASON.finditer(text):
            val = match.group(1).strip(" \t*")
            if re.search(r"[A-Za-z0-9]{2,}", val):
                return True
        for match in cls._RED_INLINE.finditer(text):
            val = match.group(1).strip(" \t*")
            if not val:
                continue
            na_match = cls._NA_OR_NONE.match(val)
            if na_match:
                if re.search(r"[A-Za-z0-9]{2,}", na_match.group(1)):
                    return True
                continue
            return True
        match = cls._RED_HEADING.search(text)
        if not match:
            return False
        rest = text[match.end():]
        next_heading = cls._NEXT_HEADING.search(rest)
        section = rest[:next_heading.start()] if next_heading else rest
        return bool(section.strip())

    async def _check_new_prs(self, project: Any, router: Optional[ProjectRouter],
                             outcome: GitHubPollOutcome) -> None:
        """The rulebook's PR rules, checked once per PR head on the lease holder's poll
        (admin, 24 Oct): the PR names the issue it closes (or is part of), one open PR per
        issue, and no test is deleted or skipped without a word. A finding is a PR comment and
        a line in the PR's topic, so it reaches the author's and the coordinator's token
        space."""
        lister = getattr(self.client, "open_prs", None)
        repo = str(getattr(project, "repo", "") or "")
        if not callable(lister) or not repo:
            return
        try:
            prs = await self._gh(lister, repo) or []
        except Exception as exc:                          # noqa: BLE001 - a poll must survive
            outcome.errors.append(f"PR checks {repo}: {exc}")
            return
        closes: Dict[str, List[int]] = {}
        for pr in prs:
            for ref in set(self._CLOSES.findall(str(pr.get("body") or ""))):
                closes.setdefault(ref, []).append(int(pr["number"]))
        changed = False
        for pr in prs:
            number, head = int(pr["number"]), str(pr.get("headRefOid") or "")
            if self.channel is not None:
                hook = getattr(self.channel, "_approval_check_pr", None)
                if callable(hook):
                    try:
                        result = hook(repo, number, view=pr, client=self.client)
                        if inspect.isawaitable(result):
                            await result
                    except Exception:                 # noqa: BLE001 - a card never fails the poll
                        logger.warning("PR approval card for %s#%s failed", repo, number,
                                       exc_info=True)
                conflict_hook = getattr(self.channel, "_conflict_wake_check", None)
                if callable(conflict_hook):
                    try:
                        result = conflict_hook(repo, number, view=pr, client=self.client)
                        if inspect.isawaitable(result):
                            await result
                    except Exception:                 # noqa: BLE001 - a wake never fails the poll
                        logger.warning("PR conflict check for %s#%s failed", repo, number,
                                       exc_info=True)
            key = f"check:{_ci_key(repo, number)}"
            if not head or self.ci_state.reported_result(key) == head:
                continue
            self.ci_state.mark_reported(key, head)
            changed = True
            findings: List[str] = []
            refs = sorted(set(self._CLOSES.findall(str(pr.get("body") or ""))), key=int)
            if not refs and not self._PART_OF.search(str(pr.get("body") or "")):
                findings.append("it names no issue it closes (`Closes #N` in the body, or "
                                "`Part of #N` for one step of a larger issue)")
            for ref in refs:
                others = [n for n in closes.get(ref, []) if n != number]
                if others:
                    findings.append(f"#{ref} already has open PR(s) "
                                    + ", ".join(f"#{n}" for n in others)
                                    + ": one issue, one pull request")
            differ = getattr(self.client, "pr_diff", None)
            diff = await self._gh(differ, repo, number) if callable(differ) else ""
            removed = len(self._TEST_REMOVED.findall(diff or ""))
            added = len(self._TEST_ADDED.findall(diff or ""))
            if removed > added:
                findings.append(f"it removes {removed - added} more test function(s) than it adds")
            if self._SKIP_ADDED.search(diff or ""):
                findings.append("it adds a test skip")
            files = pr.get("files")
            if isinstance(files, list) and files and not is_docs_only(files):
                if not self._has_red_or_reason(str(pr.get("body") or "")):
                    findings.append("it has no `Red:` block and no stated no-red reason "
                                    "(for refactors/infra, add `No red: <reason>`)")
            if not findings:
                continue
            text = (f"Transport check on #{number} at {head[:7]}: " + "; ".join(findings)
                    + ". (The rulebook, checked in transport space.)")
            try:
                await self._gh(self.client.comment, repo, number, text)
            except Exception:                             # noqa: BLE001 - the topic line stays
                logger.warning("PR check: could not comment on %s#%s", repo, number)
            if self.channel is not None:
                chat, thread = await self._event_place(project, repo, number)
                try:
                    await self.channel.send(f"🔎 {text}", chat_id=chat, thread_id=thread,
                                            silent=True, notice=True, address_peers=False)
                except Exception:                         # noqa: BLE001
                    logger.warning("PR check: could not post the finding for #%s", number)
        if changed:
            self._save_ci_state()

    async def _poll_ci_watches(self, outcome: GitHubPollOutcome,
                               router: Optional[ProjectRouter] = None) -> None:
        """Wake each waiting agent once when its PR's checks reach a terminal state (#24).

        A watch is dropped when it fires, when its PR is gone or is not a pull request, or
        after ``CI_WATCH_TTL_SECONDS`` — so a PR with no CI stops costing polls instead of
        waking a bot forever. A gh failure keeps the watch for a later poll until the TTL
        expires (#768). The result it fired for is recorded (``<sha>:<state>``) before the
        turn runs: a restart in the middle of a wake repeats it at most once more, and never
        for a run already reported.
        """
        self._router = router
        # A channel reply registers watches by writing the file directly (another writer,
        # and possibly another process): fold in anything it added since this snapshot.
        self.ci_state.merge_from(self.ci_state_path)
        if not self.ci_state.watches:
            return
        now = time.time()
        changed = False
        dropped: set = set()
        for key, watch in list(self.ci_state.watches.items()):
            if now - float(watch.get("created_at") or 0) > CI_WATCH_TTL_SECONDS:
                logger.info("stopped watching %s for CI: no result within %d h",
                            key, CI_WATCH_TTL_SECONDS // 3600)
                self.ci_state.drop(key)
                dropped.add(key)
                changed = True
                continue
            repo, number = str(watch["repo"]), int(watch["number"])
            if watch.get("pr") is not True:
                # A watch registered from a bare #N may name an issue; resolve the kind first
                # so an issue number is dropped quietly instead of becoming a GraphQL
                # "Could not resolve to a PullRequest" warning on every poll (#721).
                classify = getattr(self.client, "ref_kind_state", None)
                if callable(classify):
                    try:
                        kind = await self._gh(classify, repo, number)
                    except Exception as exc:             # a poll must never die on one watch
                        outcome.errors.append(f"CI watch {key}: {exc}")
                        logger.warning("CI watch %s could not be classified: %s", key, exc)
                        continue
                    if kind is None:
                        # A gh hiccup (timeout, rate limit, missing gh) is not proof it is an
                        # issue: fall through to pr_checks, which drops a real issue quietly
                        # and still polls a real PR (#735).
                        logger.debug("CI watch %s: could not classify #%s; trying pr_checks",
                                     key, number)
                    elif isinstance(kind, tuple) and len(kind) == 2:
                        _state, is_pr = kind
                        if not is_pr:
                            logger.debug("stopped watching %s for CI: #%s is an issue, not a "
                                         "pull request", key, number)
                            self.ci_state.drop(key)
                            dropped.add(key)
                            changed = True
                            continue
                        watch["pr"] = True
                        changed = True
            try:
                checks = await self._gh(self.client.pr_checks, repo, number)
            except Exception as exc:                     # a poll must never die on one PR
                outcome.errors.append(f"CI watch {key}: {exc}")
                logger.warning("CI watch %s could not be polled: %s", key, exc)
                continue
            if checks is None:
                # Gh answered "not a pull request" (an issue number the agent named) or it is
                # gone: the watch is not worth keeping. A gh failure raised above instead.
                logger.info("stopped watching %s for CI: gh has no checks for it", key)
                self.ci_state.drop(key)
                dropped.add(key)
                changed = True
                continue
            outcome.ci_watched += 1
            # #853: a finished run closes the owed row on this head, even when the PR is no
            # longer open (a merged PR's result is still a result).
            self._settle_owed_ci(repo, checks)
            watch["head_sha"] = checks.head_sha
            if not checks.is_open:
                # The PR was merged or closed after the agent named it (a merge notice, an
                # upgrade call): its checks are done and nothing waits on them, so this is no
                # wake — the agent would be told to "review and QA" work that already landed.
                logger.info("stopped watching %s for CI: the PR is %s", key,
                            checks.pr_state.lower() or "not open")
                self.ci_state.drop(key)
                dropped.add(key)
                outcome.ci_skipped += 1
                changed = True
                continue
            if not checks.terminal:
                continue
            revision = f"{checks.head_sha}:{checks.state}"
            if self.ci_state.reported_result(key) == revision:
                # Already woken for this exact run (a restart, or a re-registered watch).
                self.ci_state.drop(key)
                dropped.add(key)
                outcome.ci_skipped += 1
                changed = True
                continue
            self.ci_state.mark_reported(key, revision)
            self.ci_state.drop(key)
            dropped.add(key)
            self._save_ci_state(dropped)                 # before the turn: no double wake
            changed = True
            await self._wake_on_ci(watch, checks, outcome, router)
        if changed:
            self._save_ci_state(dropped)

    def _save_ci_state(self, keep_out: Any = ()) -> None:
        """Persist the watches, keeping what another writer added during a wake turn.

        The turn a wake runs can post a reply that names another PR, and registering that
        watch writes this same file; a plain save of the snapshot this poll loaded would
        erase it. So the file is re-read and merged in before every write (issue #24 review).
        """
        self.ci_state.merge_from(self.ci_state_path, keep_out=keep_out)
        self.ci_state.save(self.ci_state_path)

    def _review_settings(self) -> Any:
        """The claude-review settings in force for this bot (#1083)."""
        from swarmly.telegram.claude_reviews import ClaudeReviewSettings, effective
        probe = getattr(type(self.channel), "claude_review_settings", None)
        if callable(probe):
            try:
                found = probe(self.channel)
                if isinstance(found, ClaudeReviewSettings):
                    return found
            except Exception:                          # noqa: BLE001 - fall back to config
                logger.debug("github: could not read claude-review settings", exc_info=True)
        try:
            return effective(self.config)
        except Exception:                              # noqa: BLE001 - off without config
            return ClaudeReviewSettings()

    def _review_timeout(self) -> float:
        """The review turn's own longer limit (#1083)."""
        import math
        probe = getattr(type(self.channel), "_review_timeout_seconds", None)
        if callable(probe):
            try:
                value = float(probe(self.channel))
                if math.isfinite(value) and value > 0:
                    return value
            except Exception:                          # noqa: BLE001 - fall back
                logger.debug("github: could not read the review timeout", exc_info=True)
        configured = float(getattr(self._review_settings(), "timeout_seconds", 0) or 0)
        if configured > 0:
            return configured
        base = float(getattr(self.config.adapter, "timeout_seconds", 900) or 900)
        return float(max(1800, int(base * 2)))

    def _wants_claude_review(self, checks: PRChecks) -> bool:
        """Whether a green head starts Claude's pr-reviewer turn (#1083)."""
        if checks.state != "success":
            return False
        adapter_type = str(getattr(self.config.adapter, "type", "") or "").strip().lower()
        if adapter_type not in ("claude", "claude_thread"):
            return False
        return bool(self._review_settings().enabled)

    def _design_pointer(self, repo: str, view: Any, checks: PRChecks) -> str:
        """Where the approved design lives for a PR: its Closed/Part-of issue refs."""
        refs: List[str] = []
        body = str(getattr(view, "body", "") or "")
        for match in re.finditer(
                r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part\s+of)\s*:?\s*#(\d+)",
                body):
            number = int(match.group(1))
            link = f"https://github.com/{repo}/issues/{number}"
            if link not in refs:
                refs.append(link)
        if refs:
            return "Design/issue: " + ", ".join(refs)
        return ("Design/issue: none named in the PR body (read the PR description and its "
                "linked issue, if any)")

    @staticmethod
    def _last_reviewed_sha(view: Any, head: str, alias: str) -> str:
        """The head of the latest signed review comment on this PR, when it is not *head*."""
        from swarmly.telegram import merge_gate as mg
        comments = list(getattr(view, "comments", None) or []) + \
            list(getattr(view, "reviews", None) or [])
        for comment in reversed(comments):
            body = str(getattr(comment, "body", "") or "")
            who = mg.signer(body) or ""
            if alias and who.lower() != str(alias).strip().lower():
                continue
            if not (mg._REVIEW_MERGE.search(body) or mg._REVIEW_FIX.search(body)):
                continue
            match = re.search(r"(?im)^[ \t]*Head\s*:?[ \t]*`?([0-9a-f]{7,40})", body)
            token = match.group(1).lower() if match else ""
            if not token:
                head_match = mg.head_in_body(body, head)
                token = head_match.lower() if head_match else ""
            if token and not (str(head or "").lower().startswith(token)
                              or token.startswith(str(head or "").lower())):
                return token
        return ""

    def _review_prompt(self, repo: str, checks: PRChecks, view: Any) -> str:
        """The review turn's prompt: PR, head, design pointer and last reviewed SHA; never
        the coordinator's opinion of the change (#1083)."""
        head = checks.head_sha
        alias = str(self.config.identity.alias or "")
        design = self._design_pointer(repo, view, checks)
        last = self._last_reviewed_sha(view, head, alias)
        title = safe_title(checks.title, 120) if checks.title else ""
        url = re.sub(r"[\x00-\x1f\x7f]", "",
                     " ".join(str(checks.url
                                  or f"https://github.com/{repo}/pull/{checks.number}").split()))
        lines = [
            f"Claude review turn for {repo}#{checks.number} at head {head} "
            f"(CI green: {checks.summary()}).",
            f"PR: {url}" + (f" — {title}" if title else ""),
            design,
            f"Last reviewed SHA: {last or 'none (first review of this PR)'}",
            "",
            "Run the `pr-reviewer` subagent once for this exact head and wait for it. Do not "
            "read the diff, files, CI logs or PR threads in this session; do not review it "
            "yourself. Give the subagent only the PR number, URL, this head SHA, the design "
            "pointer and the last reviewed SHA; never your opinion of the change. The "
            "subagent works in its own checkout, posts the signed verdict comment itself and "
            "returns a short result.",
            "Reply in this topic with only that short result: the verdict, the blockers and "
            "the comment link (at most about 1,500 characters). Do not add control lines, "
            "assign work or merge.",
        ]
        return "\n".join(lines)

    async def _has_review_verdict(self, repo: str, number: int, head: str) -> bool:
        """Whether a signed review verdict comment names this head on the PR (#1083)."""
        reader = getattr(self.client, "pr_view", None)
        if not callable(reader):
            return False
        try:
            view = await self._gh(reader, repo, number)
        except Exception as exc:                       # noqa: BLE001 - unreadable is no proof
            logger.warning("review verdict check for %s#%s failed: %s", repo, number, exc)
            return False
        if view is None:
            return False
        from swarmly.telegram import merge_gate as mg
        comments = list(getattr(view, "comments", None) or []) + \
            list(getattr(view, "reviews", None) or [])
        for comment in comments:
            body = str(getattr(comment, "body", "") or "")
            if not mg.signer(body):
                continue
            if not (mg._REVIEW_MERGE.search(body) or mg._REVIEW_FIX.search(body)):
                continue
            if head and head.lower().startswith(mg.head_in_body(body, head) or "\0"):
                return True
        return False

    async def _run_claude_review(self, project: Any, chat_id: int, thread_id: Optional[int],
                                 watch: Dict[str, Any], checks: PRChecks,
                                 outcome: GitHubPollOutcome,
                                 router: Optional[ProjectRouter]) -> None:
        """One review turn, at most one retry, then a hand-off turn saying so (#1083).

        A failed, timed-out or empty review posts no verdict; nothing counts as a review.
        The transport retries once, then asks the coordinator to give the review to
        Antigravity with a different bot for QA and to say so in the topic.
        """
        repo = str(watch["repo"])
        reader = getattr(self.client, "pr_view", None)
        view = None
        if callable(reader):
            try:
                view = await self._gh(reader, repo, checks.number)
            except Exception:                          # noqa: BLE001 - prompt falls back
                logger.warning("github: PR view for review of %s#%s failed",
                               repo, checks.number, exc_info=True)
        text = self._review_prompt(repo, checks, view)
        last_error = ""
        for attempt in (1, 2):
            prompt = text if attempt == 1 else (
                text + "\n\nThis is the single retry after the first review produced no "
                       "verdict; run the pr-reviewer subagent once more for this head.")
            try:
                reply = await self._run_turn(project, chat_id, thread_id, prompt, review=True)
            except Exception as exc:                   # noqa: BLE001 - a failed attempt
                reply = None
                last_error = f"attempt {attempt} raised: {exc}"
                logger.exception("Claude review of %s#%s attempt %d failed: %s",
                                 repo, checks.number, attempt, exc)
            if not getattr(reply, "ok", True):
                last_error = (f"attempt {attempt}: "
                              f"{getattr(reply, 'error', '') or 'the turn failed'}")
            if getattr(reply, "ok", False) and \
                    await self._has_review_verdict(repo, checks.number, checks.head_sha):
                outcome.ci_wakes += 1
                outcome.delivered_topics.append((chat_id, thread_id))
                logger.info("woke %s for Claude review on %s#%s: verdict posted at %s",
                            self.config.identity.alias, repo, checks.number,
                            checks.head_sha[:7])
                return
            if reply is not None and getattr(reply, "ok", False):
                last_error = f"attempt {attempt}: no signed review verdict on {checks.head_sha[:7]}"
            logger.warning("Claude review of %s#%s head %s attempt %d: %s", repo,
                           checks.number, checks.head_sha[:7], attempt, last_error)
        handoff = (
            f"Claude review of {repo}#{checks.number} head {checks.head_sha} failed twice "
            f"({last_error or 'no verdict'}). Hand the review to Antigravity, give QA to a "
            "different bot, and say so in this topic. Do not retry the pr-reviewer subagent "
            "for this head.")
        try:
            await self._run_turn(project, chat_id, thread_id, handoff)
        except Exception as exc:                       # noqa: BLE001 - report, never crash poll
            outcome.errors.append(
                f"Claude review hand-off for {repo}#{checks.number}: {exc}")
            logger.exception("Claude review hand-off for %s#%s failed: %s", repo, checks.number,
                             exc)
            return
        outcome.ci_wakes += 1
        outcome.delivered_topics.append((chat_id, thread_id))
        logger.info("Claude review of %s#%s failed twice; handed off for Antigravity",
                    repo, checks.number)

    async def _wake_on_ci(self, watch: Dict[str, Any], checks: PRChecks,
                          outcome: GitHubPollOutcome,
                          router: Optional[ProjectRouter] = None) -> None:
        """The one turn the waiting agent gets when its PR's checks finish."""
        projects = self._effective_projects()
        # The PR's repository names its project; the watch only knows the topic it came from.
        repo_name = str(watch["repo"]).strip().lower()
        project = next((p for p in projects.values()
                        if str(getattr(p, "repo", "") or "").strip().lower() == repo_name), None)
        if project is None and watch.get("project"):
            project = projects.get(str(watch["project"]))
        if project is not None and not getattr(project, "enabled", True):
            logger.info("skipping CI wake for %s#%s: project %s is disabled",
                        watch["repo"], checks.number, project.key)
            return
        place = await self._ci_wake_place(
            project, str(watch["repo"]), checks.number,
            (int(watch.get("chat_id") or self.config.identity.home_channel_id or 0),
             watch.get("thread_id")))
        text = (f"CI finished on {watch['repo']}#{checks.number}"
                f"{f' ({checks.title[:80]})' if checks.title else ''}: {checks.summary()}.")
        if checks.state == "failure":
            text += (" Fix the failing checks — or say on the PR why they cannot be fixed — "
                     "then push again.")
        else:
            text += (" The PR is ready for review and QA -- or to merge, if both verdicts are "
                     "already on this head.")
        if checks.url:
            text += f"\n{checks.url}"
        if place is None:
            poster = getattr(self.channel, "post_admin_inbox_notice", None)
            if callable(poster):
                try:
                    sent = await poster(
                        str(getattr(project, "key", "") or ""),
                        f"CI result for {watch['repo']}#{checks.number}: {checks.summary()}."
                        + (f"\n{checks.url}" if checks.url else ""),
                        severity=("error" if checks.state == "failure" else "info"))
                except Exception as exc:               # noqa: BLE001 - report, never crash poll
                    outcome.errors.append(
                        f"CI result for {watch['repo']}#{checks.number}: {exc}")
                    logger.warning("CI result for %s#%s could not reach the Admin inbox: %s",
                                   watch["repo"], checks.number, exc)
                    return
                if sent is None:
                    outcome.errors.append(
                        f"CI result for {watch['repo']}#{checks.number}: no Admin inbox is "
                        f"bound to receive it (project {getattr(project, 'key', '')})")
                    logger.error("CI result for %s#%s has no Admin inbox to land in: "
                                 "project %s has no home topic", watch["repo"],
                                 checks.number, getattr(project, "key", ""))
                    return
                outcome.ci_wakes += 1
                return
            place = (int(self.config.identity.home_channel_id or 0), None)
        chat_id, thread_id = place
        # The same guard the notification turns use (issue #24 review): a topic with no
        # context id is refused rather than run into the shared General session. The watch
        # is already spent by now, so a refused wake is reported once and not retried.
        blocked = self._refused_topic(chat_id, thread_id)
        if blocked:
            outcome.errors.append(
                f"CI wake for {watch['repo']}#{checks.number}: refused: {blocked}")
            logger.error("CI wake for %s#%s refused: %s", watch["repo"], checks.number, blocked)
            return
        if project is None and router is not None:
            project = router.project_for(chat_id, thread_id)
        if self._wants_claude_review(checks):
            await self._run_claude_review(project, chat_id, thread_id, watch, checks,
                                          outcome, router)
            return
        try:
            reply = await self._run_turn(project, chat_id, thread_id, text)
        except Exception as exc:
            outcome.errors.append(f"CI wake for {watch['repo']}#{checks.number}: {exc}")
            logger.exception("CI wake for %s#%s failed: %s", watch["repo"], checks.number, exc)
            return
        if not getattr(reply, "ok", True):
            outcome.errors.append(
                f"CI wake for {watch['repo']}#{checks.number}: the turn did not complete "
                f"({getattr(reply, 'error', '') or 'no reason given'})")
            return
        outcome.ci_wakes += 1
        outcome.delivered_topics.append((chat_id, thread_id))
        logger.info("woke %s for CI on %s#%s: %s", self.config.identity.alias,
                    watch["repo"], checks.number, checks.state)


async def github_poll_once(
    config: AgentConfig,
    channel: Optional[AgentChannel] = None,
    client: Optional[GitHubClient] = None,
    state_path: Optional[Path] = None,
) -> GitHubPollOutcome:
    """Shared entry point for both in-transport background polling and the CLI command."""
    watcher = GitHubWatcher(config, client=client, state_path=state_path, channel=channel)
    return await watcher.poll_once()
