"""Home↔topic message directives and handover notes (#982, slice 4 of #978).

Pure helpers keep the four message kinds and the handover note's fixed shape testable
without a transport: line parsing for coordinator replies/admin messages, the recorded-facts
progress fingerprint the loop stop compares, and the 1,500-character handover note builder.

The four kinds are:

* ``INSTRUCT: #N <text>``  — home tells the topic's coordinator what to do next.
* ``HANDOVER: #N``         — home asks the topic's coordinator for a handover note.
* ``REPORT: #N done|blocked|question [text]`` — topic reports back to home.
* Delivery receipt         — code writes one when the receiving turn ran (or failed).

Messages and receipts are store records (see ``swarmly.state.keys``); this module only parses
and formats them. The channel queues, wakes and records the receipts.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple


INSTRUCT = "INSTRUCT"
HANDOVER = "HANDOVER"
REPORT = "REPORT"
KINDS = (INSTRUCT, HANDOVER, REPORT)

#: REPORT statuses; only blocked and question wake the receiving home coordinator.
REPORT_DONE = "done"
REPORT_BLOCKED = "blocked"
REPORT_QUESTION = "question"
REPORT_STATUSES = (REPORT_DONE, REPORT_BLOCKED, REPORT_QUESTION)

#: The fixed headings and length cap of a handover note.
HANDOVER_HEADINGS: Tuple[str, ...] = (
    "Goal", "Done", "Left to do", "Decisions and why", "Branch and open PRs", "Risks",
)
HANDOVER_CAP = 1500
#: How long a HANDOVER request waits for the topic coordinator's answer.
HANDOVER_TIMEOUT_SECONDS = 600.0


@dataclass(frozen=True)
class MessageDirective:
    """One parsed INSTRUCT/HANDOVER/REPORT line."""

    kind: str
    ref: str
    text: str = ""
    status: str = ""


_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_INSTRUCT = re.compile(r"^[ \t]*INSTRUCT:[ \t]*(\S+)(?:[ \t]+(.*?))?[ \t]*$", re.M)
_HANDOVER = re.compile(r"^[ \t]*HANDOVER:[ \t]*(\S+)(?:[ \t]+(.*?))?[ \t]*$", re.M)
_REPORT = re.compile(
    r"^[ \t]*REPORT:[ \t]*(\S+)[ \t]+(done|blocked|question)\b[\s,:;\-–—]*(.*?)[ \t]*$",
    re.M | re.I)
_MALFORMED = re.compile(
    r"^[ \t]*(INSTRUCT|HANDOVER|REPORT):[ \t]*(.*?)[ \t]*$", re.M)
_ISSUE_REF = re.compile(
    r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+$"
    r"|^https?://github\.com/[^/\s]+/[^/\s]+/issues/\d+$", re.I)


def parse_message_lines_with_refusals(
    body: str,
) -> Tuple[List[MessageDirective], List[Tuple[str, str]]]:
    """``(directives, refusals)`` for every directive line outside code fences.

    A line is a directive only in upper case at the start of a line, one line each (never
    inside a fence); prose mentioning ``INSTRUCT:`` is not one. A directive that does not
    name an issue ref (and a REPORT whose status is not done/blocked/question) is refused
    with a short reason instead of being silently dropped.
    """
    text = _FENCE.sub("", body or "")
    found: List[Tuple[int, str, MessageDirective]] = []
    consumed: set = set()
    for match in _INSTRUCT.finditer(text):
        ref = match.group(1).strip().strip("<>")
        if not _ISSUE_REF.match(ref):
            continue
        found.append((match.start(), match.group(0).strip(),
                      MessageDirective(INSTRUCT, ref, (match.group(2) or "").strip())))
        consumed.add(match.start())
    for match in _HANDOVER.finditer(text):
        ref = match.group(1).strip().strip("<>")
        if not _ISSUE_REF.match(ref):
            continue
        found.append((match.start(), match.group(0).strip(),
                      MessageDirective(HANDOVER, ref,
                                       (match.group(2) or "").strip())))
        consumed.add(match.start())
    for match in _REPORT.finditer(text):
        ref = match.group(1).strip().strip("<>")
        if not _ISSUE_REF.match(ref):
            continue
        found.append((match.start(), match.group(0).strip(),
                      MessageDirective(REPORT, ref, (match.group(3) or "").strip(),
                                       match.group(2).strip().lower())))
        consumed.add(match.start())
    found.sort(key=lambda item: item[0])
    directives = [item[2] for item in found]
    refusals: List[Tuple[str, str]] = []
    for match in _MALFORMED.finditer(text):
        if any(abs(match.start() - pos) < 1 for pos in consumed):
            continue
        keyword = match.group(1).upper()
        line = match.group(0).strip()
        if keyword == REPORT:
            refusals.append((line, "REPORT needs an issue and done|blocked|question"))
        else:
            refusals.append((line, f"{keyword} needs an issue reference (#N)"))
    return directives, refusals


def parse_message_lines(body: str) -> List[MessageDirective]:
    """The valid message directives in *body*, oldest first."""
    return parse_message_lines_with_refusals(body)[0]


# -- handover notes ----------------------------------------------------------------------

_HANDOVER_HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?"
    r"(Goal|Done|Left to do|Decisions and why|Branch and open PRs|Risks)"
    r"(?:\*\*)?[ \t]*:?[ \t]*(.*?)[ \t]*$", re.I | re.M)


def _extract_sections(raw: str) -> Dict[str, str]:
    text = str(raw or "").strip()
    matches = list(_HANDOVER_HEADING.finditer(text))
    if not matches:
        return {"Left to do": text} if text else {}
    canon = {heading.lower(): heading for heading in HANDOVER_HEADINGS}
    out: Dict[str, str] = {heading: "" for heading in HANDOVER_HEADINGS}
    for index, match in enumerate(matches):
        heading = canon.get(match.group(1).strip().lower())
        if heading is None:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = (match.group(2) or "").strip()
        extra = text[match.end():end].strip()
        piece = "\n".join(part for part in (body, extra) if part).strip()
        if out[heading]:
            out[heading] = (out[heading] + "\n" + piece).strip() if piece else out[heading]
        else:
            out[heading] = piece
    return out


def format_handover_note(raw: str, facts: str = "", *,
                         generated: bool = False) -> str:
    """The handover note under the six fixed headings, at most :data:`HANDOVER_CAP` chars.

    ``facts`` are the recorded facts, placed on top and authoritative ("those win over the
    note"). The model's text fills whatever sections it named; missing headings are still
    present, and a note without recognizable headings keeps its text under ``Left to do``.
    """
    sections = _extract_sections(raw)
    contents = {heading: str(sections.get(heading) or "").strip()
                for heading in HANDOVER_HEADINGS}
    facts_text = " ".join(str(facts or "").split())
    if len(facts_text) > 420:
        facts_text = facts_text[:419] + "…"

    def render() -> str:
        parts: List[str] = []
        if facts_text:
            parts.append("Recorded facts: " + facts_text)
        if generated:
            parts.append("Handover built by code from the store (coordinator did not answer).")
        for heading in HANDOVER_HEADINGS:
            value = contents[heading]
            parts.append(f"{heading}: {value}" if value else f"{heading}:")
        return "\n".join(parts)

    text = render()
    guard = 0
    while len(text) > HANDOVER_CAP and guard < 200:
        guard += 1
        excess = len(text) - HANDOVER_CAP
        candidates = [heading for heading in HANDOVER_HEADINGS
                      if len(contents[heading]) > 1]
        if candidates:
            longest = max(candidates, key=lambda heading: len(contents[heading]))
            current = contents[longest]
            ell = 0 if current.endswith("…") else 1
            keep = len(current) - excess - ell
            if keep <= 1:
                contents[longest] = ""
            else:
                contents[longest] = current[:keep].rstrip() + "…"
        elif facts_text:
            keep = len(facts_text) - excess
            facts_text = (facts_text[:keep].rstrip() + "…") if keep > 1 else ""
        else:
            break
        text = render()
    return text


def fallback_handover_note(facts: str, ref: str = "", *,
                           reason: str = "the coordinator did not answer in 10 minutes") -> str:
    """The code-built note used when the topic coordinator is frozen or times out."""
    label = ref or "this issue"
    raw = "\n".join([
        f"Goal: Hand over {label} with the recorded state below.",
        f"Done: {reason}.",
        f"Left to do: Continue {label} from the recorded facts.",
        "Decisions and why: No coordinator note was written; the recorded facts win.",
        "Branch and open PRs: See the recorded facts above and the linked PRs.",
        "Risks: The coordinator did not answer; verify the recorded state before acting.",
    ])
    return format_handover_note(raw, facts, generated=True)


# -- issue progress fingerprint ----------------------------------------------------------

_GITHUB_ISSUE = re.compile(
    r"https?://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d+)", re.I)


def _ref_issue(value: Any) -> Optional[Tuple[str, int]]:
    found = _GITHUB_ISSUE.search(str(value or ""))
    if not found:
        return None
    return found.group(1).lower(), int(found.group(2))


def _topic_records(store: Any) -> List[Tuple[int, Dict[str, Any]]]:
    if store is None or not getattr(store, "ready", False):
        return []
    from swarmly.state import keys as K
    keys_fn = getattr(store, "keys", None)
    read_fn = getattr(store, "read", None)
    if not callable(keys_fn) or not callable(read_fn):
        return []
    out: List[Tuple[int, Dict[str, Any]]] = []
    try:
        keys = keys_fn("topic/")
    except Exception:                              # noqa: BLE001
        return []
    for key in keys:
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        try:
            data = read_fn(key)
        except Exception:                          # noqa: BLE001
            data = None
        if isinstance(data, dict):
            out.append((int(place[0]), data))
    return out


def _issue_topics(store: Any, repo: str, number: int) -> List[Tuple[int, Dict[str, Any], Dict[str, Any]]]:
    want_repo = str(repo or "").strip().lower()
    out: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []
    for tid, data in _topic_records(store):
        for raw in data.get("links") or []:
            if not isinstance(raw, dict) or raw.get("role") != "work":
                continue
            parsed = _ref_issue(raw.get("ref"))
            if parsed is not None and parsed[0] == want_repo and parsed[1] == int(number):
                out.append((tid, data, raw))
    return out


def progress_fingerprint(store: Any, repo: str, number: int) -> str:
    """The issue's phase, assignees and linked PRs as one comparable string.

    The loop stop compares this before and after each message: a phase change, an assignee
    change (or a PR added/closed/changed) resets the exchange counter; anything else does not.
    """
    matches = _issue_topics(store, repo, number)
    if not matches:
        return "missing"
    parts: List[str] = []
    topic_ids: set = set()
    for tid, data, link in matches:
        topic_ids.add(tid)
        assignees = []
        for item in list(link.get("assignees") or []) \
                + list(link.get("reviewers") or []):
            if isinstance(item, dict):
                assignees.append(f"{item.get('agent') or item.get('as') or ''}:"
                                 f"{item.get('as') or item.get('role') or ''}")
            else:
                assignees.append(str(item))
        prs = []
        for raw in data.get("links") or []:
            if not isinstance(raw, dict):
                continue
            if raw.get("kind") != "pr" and "/pull/" not in str(raw.get("ref") or ""):
                continue
            issue_ref = _ref_issue(raw.get("issue"))
            same_issue = (issue_ref == (str(repo).strip().lower(), int(number))) \
                if issue_ref is not None else False
            if raw.get("issue") and not same_issue:
                continue
            prs.append("|".join(str(x or "") for x in (
                raw.get("ref"), raw.get("role"), raw.get("status"),
                raw.get("phase"), raw.get("title"))))
        parts.append(f"{tid}:{link.get('phase')}:{link.get('status')}:"
                     f"{','.join(sorted(assignees))}:{';'.join(sorted(prs))}")
    # A PR linked to this issue in another topic still counts (#982: PR change).
    for tid, data in _topic_records(store):
        if tid in topic_ids:
            continue
        for raw in data.get("links") or []:
            if not isinstance(raw, dict):
                continue
            if _ref_issue(raw.get("issue")) != (str(repo).strip().lower(), int(number)):
                continue
            parts.append(f"pr:{tid}:{raw.get('ref')}:{raw.get('role')}:"
                         f"{raw.get('status')}:{raw.get('phase')}:{raw.get('title')}")
    return ";".join(sorted(parts)) or "missing"


def handover_facts(store: Any, repo: str, number: int) -> str:
    """A compact, deterministic facts line for an issue's work topic and PRs."""
    repo_s = str(repo or "").strip().lower()
    matches = _issue_topics(store, repo_s, number)
    link = None
    data: Dict[str, Any] = {}
    topic_id = None
    for tid, topic_data, raw in matches:
        topic_id, data, link = tid, topic_data, raw
        break
    if link is None:
        return f"issue {repo_s}#{number}; no open work link recorded"
    title = str(data.get("title") or link.get("title") or f"topic {topic_id}").strip()
    issue_title = str(link.get("title") or "").strip()
    phase = str(link.get("phase") or "none")
    status = str(link.get("status") or "open")
    assignees = []
    for item in list(link.get("assignees") or []) \
            + list(link.get("reviewers") or []):
        if isinstance(item, dict):
            assignees.append(f"{item.get('agent') or '?'} ({item.get('as') or item.get('role') or '?'})")
        elif item:
            assignees.append(str(item))
    prs = []
    for raw in data.get("links") or []:
        if not isinstance(raw, dict):
            continue
        if raw.get("kind") != "pr" and "/pull/" not in str(raw.get("ref") or ""):
            continue
        issue_ref = _ref_issue(raw.get("issue"))
        if raw.get("issue") and issue_ref != (repo_s, int(number)):
            continue
        ref = str(raw.get("ref") or "")
        pr_num = ref.rsplit("/", 1)[-1] if ref else "?"
        pr_title = str(raw.get("title") or "").strip()
        prs.append(f"#{pr_num} [{raw.get('role') or 'work'}/{raw.get('status') or 'open'}]"
                   + (f" {pr_title}" if pr_title else ""))
    issue_line = f"issue {repo_s}#{number}" + (f" «{issue_title}»" if issue_title else "")
    branch = str(link.get("branch") or "").strip()
    parts = [
        issue_line,
        f"topic «{title}» (#{topic_id})",
        f"phase {phase}",
        f"status {status}",
        f"assignees {', '.join(sorted(assignees)) or 'none'}",
        f"branch {branch}" if branch else "",
        f"PRs {', '.join(sorted(prs)) or 'none'}",
    ]
    parts = [part for part in parts if part]
    return "; ".join(parts)
