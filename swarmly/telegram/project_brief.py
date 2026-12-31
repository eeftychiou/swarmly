"""The project brief: what a project coordinator is told, built in code (dashboard v2 §6.3).

Slice 5.4 (#645). A project coordinator's turns in the project's topics carry a short brief
built from the store -- repo, state, members and roles, the open items and the owed rows --
instead of costing a search every turn. It is capped so it costs a few hundred tokens per
session: the channel adds it once per adapter session and again only when it changes.

The brief is built **from the store**, never from GitHub or the filesystem: it is the
registry's own reading, so it is right on a bot that has not run a command yet and costs no
network call. ``build`` needs a channel for its router, topics and owed table; ``render`` is
pure, so every section and the cap are unit tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from swarmly.state import keys as K
from swarmly.telegram import lesson_inbox
from swarmly.telegram import topic_filter
from swarmly.telegram.owed import item_of
from swarmly.telegram.projects import (project_members, project_state,
                                       resolve_member_names)

#: §6.3: the brief is capped at 1,500 characters, so it costs a few hundred tokens per
#: session rather than per turn.
BRIEF_CAP = 1500

#: Where a truncated brief says the rest is: the store still holds every section.
CUT = "…"


@dataclass(frozen=True)
class Brief:
    """What the brief says: plain facts, so ``render`` has nothing to fetch."""

    key: str
    repo: str = ""
    state: str = ""
    #: alias -> its roles in the project, in the project's coordinator-succession order.
    members: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    #: ``#N (tracking)`` / ``#N (development)``, in the order the topics record them.
    open_items: Tuple[str, ...] = ()
    #: ``<debtor> owes <what> for <item>`` for the rows this project's topics carry.
    owed: Tuple[str, ...] = ()
    #: Pending lesson candidates in the project's inbox (#1116 S1).
    pending_candidates: int = 0


def session_key(adapter: Any, context: Optional[str]) -> Optional[str]:
    """The adapter session a turn in *context* resumes, or None when this turn is its own.

    A runtime that starts every message fresh has no session to remember a brief in, so the
    channel sends it each turn (it is capped); one that resumes a session is remembered by
    that session's id, which changes on ``/rotate`` and so brings the brief back.
    """
    mode = getattr(adapter, "topic_mode", None)
    try:
        if not callable(mode) or str(mode(context) or "") != "session":
            return None
    except Exception:                                  # noqa: BLE001 - a brief is never fatal
        return None
    # Claude names its session through prompt_session_key, Reasonix through session_for;
    # both take the discussion's context id.
    for name in ("prompt_session_key", "session_for"):
        reader = getattr(adapter, name, None)
        if not callable(reader):
            continue
        try:
            key = reader(context)
        except Exception:                              # noqa: BLE001 - try the other reader
            key = None
        if key:
            return str(key)
    return None


def build(channel: Any, project: Any) -> Brief:
    """The brief for *project*, read from the channel's state store.

    A missing or unready store yields the project's own facts without the store's: repo,
    state and members come from the project record the router already holds.
    """
    key = str(getattr(project, "key", "") or "")
    store = getattr(getattr(channel, "state_link", None), "store", None)
    ready = store is not None and getattr(store, "ready", False)
    # The store's own record first, so a project paused a turn ago reads paused now, not
    # only after the next router sync; the router's project is the fallback (config-only).
    record = (store.read(K.project(key)) or {}) if ready else {}
    members = resolve_member_names(
        project_members(record, getattr(project, "members", None)),
        getattr(channel, "config", None))
    brief = Brief(
        key=key,
        repo=str(record.get("repo") or getattr(project, "repo", "") or ""),
        state=str(record.get("state") or "").strip().lower() or project_state(project),
        members=tuple((str(alias), tuple(str(role) for role in (spec.get("roles") or [])))
                      for alias, spec in members.items()),
    )
    if not ready:
        return brief
    threads = _project_threads(channel, key)
    lines, numbered = _items(store, threads)
    inbox = store.read(K.memory_inbox(key))
    pending = lesson_inbox.count_pending(inbox, lesson_inbox.now_for(store, channel))
    return Brief(
        key=brief.key, repo=brief.repo, state=brief.state, members=brief.members,
        open_items=tuple(lines),
        owed=tuple(_owed_rows(channel, numbered, _contexts(channel, threads))),
        pending_candidates=pending,
    )


def _contexts(channel: Any, threads: Sequence[Tuple[int, int]]) -> set:
    """The discussion ids the project's topics stand for (owed rows name one)."""
    reader = getattr(getattr(channel, "topics", None), "context", None)
    out = set()
    for chat_id, thread_id in threads:
        try:
            context = reader(chat_id, thread_id) if callable(reader) else None
        except Exception:                              # noqa: BLE001 - no context, no match
            context = None
        if context:
            out.add(str(context))
    return out


def _project_threads(channel: Any, key: str) -> List[Tuple[int, int]]:
    """``(chat_id, thread_id)`` for the project's topics, from the router."""
    router = getattr(channel, "router", None)
    reader = getattr(router, "topics_of", None)
    if not callable(reader):
        return []
    try:
        return [(int(chat), int(thread)) for chat, thread in reader(key)]
    except Exception:                                  # noqa: BLE001 - no topics, no items
        return []


def _items(store: Any, threads: Sequence[Tuple[int, int]]) -> Tuple[List[str], set]:
    """The open tracking issues and work items the project's topics record, de-duplicated.

    A closed or archived topic record is skipped, and so is a closed or abandoned link: a
    finished round leaves the brief's open items. Returns the lines in the project's order and
    the ``#N``s they name, so owed rows can be matched by item as well as by the topic they
    were made in.
    """
    lines: List[str] = []
    numbered: set = set()
    for _chat_id, thread_id in threads:
        record = store.read(K.topic(thread_id)) or {}
        if not isinstance(record, dict):
            continue
        status = str(record.get("status") or "open").strip().lower()
        if record.get("archived") or status != "open":
            continue
        links = record.get("links")
        for link in links or []:
            if not isinstance(link, dict):
                continue
            role = str(link.get("role") or "")
            if role not in ("tracking", "work"):
                continue
            if str(link.get("status") or "open").strip().lower() != "open":
                continue
            item = item_of(link.get("title")) or item_of(link.get("ref"))
            if not item or item in numbered:
                continue
            numbered.add(item)
            if role == "tracking":
                label = "tracking"
            else:
                label = topic_filter.display_phase(link) or "work"
            lines.append(f"{item} ({label})")
    return lines, numbered


def _owed_rows(channel: Any, items: set, contexts: set) -> List[str]:
    """This project's open owed rows, one short line each.

    The store's table is the one table there is (#472): every bot publishes its own rows to
    it, so the store is read here rather than a local copy that can lag behind.
    """
    link = getattr(getattr(channel, "state_link", None), "owed_from_store", None)
    try:
        rows: Sequence[Any] = link() if callable(link) else []
    except Exception:                                  # noqa: BLE001 - a brief is never fatal
        rows = []
    out: List[str] = []
    for row in rows:
        if not getattr(row, "is_open", False):
            continue
        item = str(getattr(row, "item", "") or "")
        topic = str(getattr(row, "topic", "") or "")
        if not ((item and item in items) or (topic and topic in contexts)):
            continue
        line = _owed_line(row)
        if line and line not in out:
            out.append(line)
    return out


def _owed_line(row: Any) -> str:
    """``DeepSeek owes a progress report for #645``; no repeated subject."""
    text = f"{row.debtor} owes {row.owes}"
    subject = str(getattr(row, "subject", "") or "")
    if subject and subject.lower() not in text.lower():
        text += f" for {subject}"
    return text


def plan_pointer(brief: Brief) -> str:
    """The sentence pointing an acting coordinator at the project's living plan (#686).

    The plan is the open tracking issue's body; its number is already in the brief's open
    items. No open tracking issue means no plan to point at, so the line is empty.
    """
    refs = [line.split(" ", 1)[0] for line in brief.open_items
            if line.endswith(" (tracking)")]
    if not refs:
        return ""
    return f"Read the plan in {', '.join(refs)} before acting."


def render(brief: Brief, cap: int = BRIEF_CAP) -> str:
    """The brief as the one block the channel prepends, never longer than *cap*.

    Open and Owed are kept when the block does not fit: the members line and the item lists
    are shortened with :data:`CUT` instead (so a reader can always tell a short brief from a
    complete one), and the lesson count line, when present, stays before Owed.
    """
    if cap <= 0:
        return ""
    header = (f"[Project brief for {brief.key or 'this project'} from the store"
              + _facts(brief) + ".")
    members = ", ".join(_member(alias, roles)
                        for alias, roles in brief.members) or "none assigned"
    open_items = "; ".join(brief.open_items) or "none"
    owed = "; ".join(brief.owed)
    memory_line = (f"Memory: {lesson_inbox.pending_phrase(brief.pending_candidates)}."
                   if brief.pending_candidates > 0 else "")
    footer = "It is rebuilt only when it changes.]"

    fields = {"members": members, "open": open_items, "owed": owed}

    def build() -> str:
        lines = [header, f"Members: {fields['members']}.",
                 f"Open: {fields['open']}."]
        if memory_line:
            lines.append(memory_line)
        if brief.owed:
            lines.append(f"Owed: {fields['owed']}.")
        lines.append(footer)
        return "\n".join(lines)

    text = build()
    guard = 0
    while len(text) > cap and guard < 300:
        guard += 1
        excess = len(text) - cap
        trimmable = []
        if fields["members"] and fields["members"] != "none assigned":
            trimmable.append("members")
        if fields["open"] and fields["open"] != "none":
            trimmable.append("open")
        if brief.owed and fields["owed"] and fields["owed"] != CUT:
            trimmable.append("owed")
        if not trimmable:
            break
        key = max(trimmable, key=lambda name: len(fields[name]))
        current = fields[key]
        keep = max(0, len(current) - excess - 1)
        if keep <= 1:
            shortened = CUT
        else:
            shortened = current[:keep].rstrip() + CUT
        if shortened == current:
            break
        fields[key] = shortened
        text = build()
    if len(text) <= cap:
        return text
    # Last resort: trim the whole block, still marked.
    return text[: cap - 1].rstrip() + CUT


def _facts(brief: Brief) -> str:
    facts = []
    if brief.repo:
        facts.append(f"repo {brief.repo}")
    if brief.state:
        facts.append(f"state {brief.state}")
    return (": " + ", ".join(facts)) if facts else ""


def _member(alias: str, roles: Sequence[str]) -> str:
    return f"{alias} ({', '.join(roles)})" if roles else alias
