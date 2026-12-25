"""The home coordinator's records and directives (#983, slice 5 of #978).

Code builds the topic table from the shared store on each read, renders the block a new home
session loads (role, rules, memory, table, open questions, the last ten home messages) and
parses the two control lines the home coordinator writes: ``ROUTE:`` for a waiting issue and
``FILED:`` after creating a GitHub issue. Everything here is pure or a read of the store: the
channel owns the turns, the lease holder applies routes and opens topics.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from swarmly.state import keys as K
from swarmly.telegram.projects import (parse_store_topics, parse_topic_members)
from swarmly.telegram.owed import item_of

#: A waiting issue waits this long for a valid ROUTE line before code opens a new topic.
ROUTE_TIMEOUT_SECONDS = 600.0

#: Home restarts its session by these limits, whichever comes first (#978).
HOME_SESSION_IDLE_SECONDS = 1800.0
HOME_SESSION_TURNS = 15
HOME_SESSION_TOKENS = 60_000
HOME_RECENT_MESSAGES = 10

#: What "session % full" is measured against when no tighter limit is known.
CONTEXT_WINDOW_TOKENS = 200_000

_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_ROUTE = re.compile(r"^[ \t]*ROUTE:[ \t]*(\S+)[ \t]+(new|to)[ \t]+(.*?)[ \t]*$", re.M | re.I)
_FILED = re.compile(r"^[ \t]*FILED:[ \t]*(\S+)[ \t]*$", re.M)
_REF = re.compile(
    r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+$"
    r"|^https?://github\.com/[^/\s]+/[^/\s]+/issues/\d+$", re.I)
_TARGET = re.compile(r"^(\d+)(?:[ \t]*\|[ \t]*(.*))?$")
_TITLE_CUT = re.compile(r"^[\s—–:-]+")


@dataclass(frozen=True)
class RouteDecision:
    """One parsed ``ROUTE: #N new — title | why`` or ``ROUTE: #N to <id> | why`` line."""

    ref: str
    kind: str                  # "new" or "to"
    title: str = ""
    target: Optional[int] = None
    why: str = ""


def _without_fences(text: str) -> str:
    return _FENCE.sub(lambda m: "\n" * m.group(0).count("\n"), text or "")


def parse_route_lines(text: str) -> List[RouteDecision]:
    """The valid ``ROUTE:`` lines outside code fences, oldest first."""
    body = _without_fences(text)
    out: List[RouteDecision] = []
    for match in _ROUTE.finditer(body):
        ref = match.group(1).strip().strip("<>")
        kind = match.group(2).strip().lower()
        rest = (match.group(3) or "").strip()
        if not _REF.match(ref):
            continue
        if kind == "new":
            title, _, why = rest.partition("|")
            title = _TITLE_CUT.sub("", title).strip()
            if not title:
                continue
            out.append(RouteDecision(ref=ref, kind="new", title=title,
                                     why=" ".join(why.split())))
        else:
            found = _TARGET.match(rest)
            if not found:
                continue
            out.append(RouteDecision(ref=ref, kind="to", target=int(found.group(1)),
                                     why=" ".join((found.group(2) or "").split())))
    return out


def strip_route_lines(text: str) -> str:
    """*text* without its upper-case ``ROUTE:`` control lines (outside fences)."""
    body = str(text or "")
    out: List[str] = []
    fenced = False
    for line in body.splitlines(keepends=True):
        if line.strip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if not fenced and re.match(r"^[ \t]*ROUTE:", line, re.I):
            continue
        out.append(line)
    return "".join(out).strip()


def parse_filed_lines(text: str) -> List[str]:
    """The issue refs in ``FILED:`` lines outside code fences, oldest first."""
    body = _without_fences(text)
    return [m.group(1).strip().strip("<>") for m in _FILED.finditer(body)
            if _REF.match(m.group(1).strip().strip("<>"))]


def strip_filed_lines(text: str) -> str:
    """*text* without its upper-case ``FILED:`` control lines (outside fences)."""
    body = str(text or "")
    out: List[str] = []
    fenced = False
    for line in body.splitlines(keepends=True):
        if line.strip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if not fenced and re.match(r"^[ \t]*FILED:", line, re.I):
            continue
        out.append(line)
    return "".join(out).strip()


# -- the topic table ---------------------------------------------------------------------

def _parse_iso(value: Any) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _project_topic_ids(channel: Any, project: Any, home: Any) -> List[int]:
    """Every topic id the project's fresh store record (or settings) binds, in order."""
    key = str(getattr(project, "key", "") or "")
    store = getattr(getattr(channel, "state_link", None), "store", None)
    ready = store is not None and getattr(store, "ready", False)
    record = (store.read(K.project(key)) or {}) if ready and key else {}
    out: List[int] = []
    seen = set()

    def add(cid: Any, tid: Any) -> None:
        try:
            thread = int(tid)
        except (TypeError, ValueError):
            return
        if thread <= 0 or thread in seen:
            return
        if cid is not None and home is not None:
            try:
                if int(cid) != int(home):
                    return
            except (TypeError, ValueError):
                return
        seen.add(thread)
        out.append(thread)

    for cid, tid in parse_store_topics(record.get("topics")):
        add(cid, tid)
    for pair in parse_topic_members(record.get("topic_members"), home):
        try:
            add(pair[0], pair[1])
        except (TypeError, ValueError):
            continue
    if not out:
        for cid, tid in getattr(project, "topics", None) or ():
            add(cid, tid)
    return out


def _topic_open(channel: Any, thread: int) -> Optional[Dict[str, Any]]:
    store = getattr(getattr(channel, "state_link", None), "store", None)
    if store is None or not getattr(store, "ready", False):
        return None
    try:
        data = store.read(K.topic(int(thread)))
    except Exception:                                  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get("status") or "open").strip().lower() != "open":
        return None
    if data.get("archived"):
        return None
    return data


def _topic_title(channel: Any, home: Any, thread: int, record: Dict[str, Any]) -> str:
    title = str(record.get("title") or "").strip()
    if not title and home is not None:
        topics = getattr(channel, "topics", None)
        reader = getattr(topics, "name", None)
        if callable(reader):
            try:
                title = str(reader(int(home), int(thread)) or "").strip()
            except Exception:                          # noqa: BLE001
                title = ""
    return title or f"topic {thread}"


def _topic_items(record: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """(``#N phase (agents)`` lines, the ``#N`` items they name) for a topic record."""
    lines: List[str] = []
    items: List[str] = []
    for link in record.get("links") or ():
        if not isinstance(link, dict) or link.get("role") != "work":
            continue
        if str(link.get("status") or "open").strip().lower() != "open":
            continue
        item = item_of(link.get("title")) or item_of(link.get("ref"))
        if not item:
            continue
        if item not in items:
            items.append(item)
        phase = str(link.get("phase") or "work").strip()
        names = [str(a.get("agent") or "").strip()
                 for a in link.get("assignees") or () if isinstance(a, dict)]
        names = [name for name in names if name]
        who = f" ({', '.join(names)})" if names else ""
        lines.append(f"{item} {phase}{who}")
    return lines, items


def _owed_rows(channel: Any) -> List[Any]:
    reader = getattr(getattr(channel, "state_link", None), "owed_from_store", None)
    try:
        return list(reader()) if callable(reader) else []
    except Exception:                                  # noqa: BLE001
        return []


def _waits(channel: Any, record: Dict[str, Any], items: Sequence[str], home: Any,
           thread: int) -> List[str]:
    out: List[str] = []
    topics = getattr(channel, "topics", None)
    context_reader = getattr(topics, "context", None)
    context = ""
    if callable(context_reader) and home is not None:
        try:
            context = str(context_reader(int(home), int(thread)) or "")
        except Exception:                              # noqa: BLE001
            context = ""
    place = f"tg-{int(thread)}"
    for row in _owed_rows(channel):
        if not getattr(row, "is_open", False):
            continue
        row_item = str(getattr(row, "item", "") or "")
        row_topic = str(getattr(row, "topic", "") or "")
        if not (row_item and row_item in items) \
                and row_topic not in {context, place}:
            continue
        owes = str(getattr(row, "owes", "") or "").strip()
        debtor = str(getattr(row, "debtor", "") or "").strip()
        line = f"{owes} from {debtor}" if debtor and owes else (owes or debtor)
        if line and line not in out:
            out.append(line)
    return out


def _active_text(channel: Any, home: Any, thread: int, record: Dict[str, Any],
                 now: float) -> str:
    stamp = _parse_iso(record.get("last_activity"))
    if stamp is None:
        topics = getattr(channel, "topics", None)
        reader = getattr(topics, "last_seen", None)
        if callable(reader) and home is not None:
            try:
                stamp = reader(int(home), int(thread))
            except Exception:                          # noqa: BLE001
                stamp = None
    if stamp is None:
        return "active unknown"
    minutes = max(0, int((float(now) - float(stamp)) // 60))
    return f"active {minutes} min ago"


def _topic_coordinator(channel: Any, project: Any, home: Any, thread: int) -> str:
    resolver = getattr(channel, "_topic_roster_coordinator", None)
    if callable(resolver) and home is not None:
        try:
            found = str(resolver(project, int(home), int(thread)) or "").strip()
        except Exception:                              # noqa: BLE001
            found = ""
        if found:
            return found
    resolver = getattr(channel, "project_coordinator", None)
    if callable(resolver):
        try:
            return str(resolver(project) or "").strip()
        except Exception:                              # noqa: BLE001
            return ""
    return ""


def _session_text(channel: Any, project: Any, home: Any, thread: int,
                  record: Dict[str, Any]) -> str:
    store = getattr(getattr(channel, "state_link", None), "store", None)
    if store is None or not getattr(store, "ready", False):
        return "session unknown"
    coordinator = _topic_coordinator(channel, project, home, thread)
    tokens: Optional[int] = None
    if coordinator:
        try:
            agent_record = store.read(K.topic_agent(int(thread), coordinator)) or {}
        except Exception:                              # noqa: BLE001
            agent_record = {}
        if isinstance(agent_record, dict):
            raw = agent_record.get("input_tokens")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                tokens = raw
    if tokens is None and coordinator:
        try:
            last = store.read(K.agent(coordinator, "last-turn")) or {}
        except Exception:                              # noqa: BLE001
            last = {}
        if isinstance(last, dict) and last.get("thread_id") in (None, int(thread)):
            raw = last.get("tokens_in")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                tokens = raw
    if tokens is None:
        return "session unknown"
    pct = int(round(tokens * 100.0 / CONTEXT_WINDOW_TOKENS))
    return f"session {pct}% full"


def project_topic_ids(channel: Any, project: Any) -> List[int]:
    """The open-topic ids the project's fresh store record binds (for FILED checks)."""
    identity = getattr(getattr(channel, "config", None), "identity", None)
    home = getattr(identity, "home_channel_id", None)
    return _project_topic_ids(channel, project, home)


def topic_lines(channel: Any, project: Any, *, now: Optional[float] = None) -> List[str]:
    """One rendered line per open topic of *project*, built from the store on each call."""
    identity = getattr(getattr(channel, "config", None), "identity", None)
    home = getattr(identity, "home_channel_id", None)
    moment = now
    if moment is None:
        reader = getattr(channel, "_message_clock", None)
        if callable(reader):
            try:
                moment = float(reader())
            except Exception:                          # noqa: BLE001
                moment = time.time()
        else:
            moment = time.time()
    lines: List[str] = []
    from swarmly.github.monitor_text import safe_title
    for thread in _project_topic_ids(channel, project, home):
        record = _topic_open(channel, thread)
        if record is None:
            continue
        title = safe_title(_topic_title(channel, home, thread, record))
        items, item_refs = _topic_items(record)
        waits = _waits(channel, record, item_refs, home, thread)
        parts = [f"«{title}» (topic {thread})",
                 ", ".join(items) if items else "no open work"]
        if waits:
            parts.append("waits: " + "; ".join(waits))
        parts.append(_active_text(channel, home, thread, record, moment))
        parts.append(_session_text(channel, project, home, thread, record))
        lines.append(" · ".join(parts))
    return lines


def render_topic_table(channel: Any, project: Any, *,
                       now: Optional[float] = None) -> str:
    """The topic table block, headed so a prompt makes clear where it came from."""
    lines = topic_lines(channel, project, now=now)
    body = "\n".join(f"- {line}" for line in lines) if lines else "no open topics."
    return "Topic table (from the store, rebuilt each read):\n" + body


# -- open questions and the new-session briefing -----------------------------------------

def open_questions(channel: Any, project: Any) -> List[str]:
    """Recorded questions still open: admin-owed ``admin`` rows and ``question`` reports."""
    out: List[str] = []
    repo = str(getattr(project, "repo", "") or "").strip().lower()
    for row in _owed_rows(channel):
        if not getattr(row, "is_open", False) or str(getattr(row, "kind", "")) != "admin":
            continue
        item = str(getattr(row, "item", "") or "").strip()
        owes = str(getattr(row, "owes", "") or "").strip() or "an answer"
        opened = str(getattr(row, "opened_by", "") or "").strip()
        text = item or "project"
        if opened.lower().startswith("question:"):
            text += ": " + opened.split(":", 1)[1].strip()
        else:
            text += f": {owes}"
        if text not in out:
            out.append(text)
    store = getattr(getattr(channel, "state_link", None), "store", None)
    if store is not None and getattr(store, "ready", False) and repo:
        try:
            keys = list(store.keys(K.REPORT_PREFIX))
        except Exception:                              # noqa: BLE001
            keys = []
        for key in keys:
            parsed = K.issue_report_of(key)
            if parsed is None or parsed[0] != repo:
                continue
            value = store.read(key)
            if not isinstance(value, dict):
                continue
            if str(value.get("status") or "").strip().lower() != "question":
                continue
            text = f"#{parsed[1]}: " + str(value.get("text") or "").strip()
            if text not in out:
                out.append(text)
    return out


def render_home_briefing(*, role_text: str, rules: str, memory: str, table: str,
                         questions: Sequence[str], recent: Sequence[str]) -> str:
    """The block a new home session loads, in the design's order (#978)."""
    rules_text = str(rules) if str(rules) else "(none recorded)"
    memory_text = str(memory) if str(memory) else "(none)"
    parts: List[str] = [
        "[Home coordinator session — rebuilt from records]",
        "Role:\n" + (role_text.strip() or "(none)"),
        "Rules:\n" + rules_text,
        "Project memory:\n" + memory_text
        + "\n(To update it, end your reply with a PROJECT_MEMORY: block: Facts: and dated "
        "Lessons: lines, then END PROJECT_MEMORY.)",
        table.strip() or "Topic table (from the store, rebuilt each read):\nno open topics.",
        "Open questions:\n" + ("\n".join(f"- {q}" for q in questions)
                               if questions else "- none"),
        "Last 10 messages in home (oldest first):\n" + (
            "\n".join(f"- {line}" for line in recent)
            if recent else "- none"),
    ]
    return "\n\n".join(parts)
