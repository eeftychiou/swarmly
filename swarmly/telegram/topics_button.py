"""The home topic's pinned Topics button and its paged list (#1022, slice 4 of #1018).

One small message pinned in each project's home topic carries a **Topics** button. A tap
renders the project's open topics in place (same message, no new messages) with one button per
topic that opens it in Telegram, highest-priority first: **needs you** (the same Admin inbox
actions), then the most recently active. Every entry shows its title, short state, open issue
numbers and last activity. Long lists are paged, archived topics are hidden behind an
`Archived (N)` button that opens the separate archived view, and the dashboard's project view
uses the same state function.

Pure rendering and state derivation: the channel owns the Telegram calls, the store reads and
the admin gate.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from swarmly.github.monitor_text import safe_title
from swarmly.telegram import topic_filter
from swarmly.telegram.owed import ADMIN, item_of
from swarmly.telegram.topic_open import topic_link

#: Callback-data prefix, distinct from card (`ntc:`) and control (`ctl:`) presses.
PREFIX = "tbt:"
#: Marker/heading on the pinned message so it is recognisable in chat and tests.
MARKER = "Topics"
BUTTON_LABEL = "Topics"
PAGE_SIZE = 6

MODE_OPEN = "open"
MODE_ARCHIVED = "archived"

#: The five short states, in priority order for the list layout.
NEEDS_YOU = "needs you"
WORKING = "working"
WAITING = "waiting"
FINISHED = "finished"
IDLE = "idle"
STATES = (NEEDS_YOU, WORKING, WAITING, FINISHED, IDLE)

_PROJECT_KEY = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


def callback(mode: str, project: str, page: int = 0) -> str:
    """Callback data for one Topics view/page: ``tbt:<mode>:<page>:<project>``."""
    return f"{PREFIX}{mode}:{int(page)}:{str(project or '').strip()}"


def parse_callback(data: str) -> Optional[Tuple[str, str, int]]:
    """``(mode, project, page)`` for a Topics button, else None."""
    text = str(data or "")
    if not text.startswith(PREFIX):
        return None
    parts = text[len(PREFIX):].split(":", 2)
    if len(parts) != 3:
        return None
    mode, page_raw, project = parts
    if mode not in (MODE_OPEN, MODE_ARCHIVED):
        return None
    if not _PROJECT_KEY.fullmatch(project or ""):
        return None
    try:
        page = int(page_raw)
    except (TypeError, ValueError):
        return None
    if page < 0:
        return None
    return mode, project, page


def initial_text(project: str) -> str:
    return f"{MARKER} — {safe_title(str(project or ''))}"


def initial_markup(project: str) -> List[List[Dict[str, Any]]]:
    return [[{"text": BUTTON_LABEL, "callback_data": callback(MODE_OPEN, project, 0)}]]


def _links(record: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [dict(link) for link in (record.get("links") or ())
            if isinstance(link, Mapping)]


def _work_links(record: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [link for link in _links(record)
            if str(link.get("role") or "work").strip().lower() == "work"]


def _live(link: Mapping[str, Any]) -> bool:
    if topic_filter.item_state(link) != "open":
        return False
    return topic_filter.item_stage(link) not in topic_filter.DONE_STAGES


def open_issue_numbers(record: Mapping[str, Any]) -> List[str]:
    """Open work item numbers (``#12``...) in the order the record lists them."""
    out: List[str] = []
    for link in _work_links(record):
        if not _live(link):
            continue
        item = item_of(link.get("title")) or item_of(link.get("ref"))
        if item and item not in out:
            out.append(item)
    return out


def _value(row: Any, name: str, default: Any = "") -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def row_belongs(row: Any, record: Mapping[str, Any], *,
                chat_id: Optional[int] = None, thread_id: Optional[int] = None,
                home_chat_id: Optional[int] = None) -> bool:
    """Whether an owed row names this topic (its place token or one of its items)."""
    if not bool(_value(row, "is_open", True)):
        state = str(_value(row, "state", "open") or "open").strip().lower()
        if state and state != "open":
            return False
    tid = thread_id
    if tid is None:
        try:
            tid = int(record.get("topic_id"))
        except (TypeError, ValueError):
            tid = None
    topic = str(_value(row, "topic", "") or "").strip().lower()
    candidates = set()
    if tid is not None:
        candidates.add(f"tg-{int(tid)}")
        if chat_id is not None and home_chat_id is not None \
                and int(chat_id) != int(home_chat_id):
            candidates.add(f"{int(chat_id)}/{int(tid)}")
    if topic and topic in candidates:
        return True
    item = str(_value(row, "item", "") or "").strip()
    if not item:
        return False
    wanted = item_of(item) or item
    for link in _links(record):
        for field in ("title", "ref"):
            if item_of(link.get(field)) == wanted:
                return True
    return False


def _epoch(stamp: Any) -> Optional[float]:
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return float(stamp)
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        import datetime
        return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return None


def derive_state(record: Mapping[str, Any], *, owed_rows: Sequence[Any] = (),
                 admin_needed: bool = False, running: bool = False,
                 now: float, chat_id: Optional[int] = None,
                 thread_id: Optional[int] = None,
                 home_chat_id: Optional[int] = None,
                 fallback_activity: Optional[float] = None) -> Dict[str, Any]:
    """The topic's short state, open issue numbers and activity, from stored records."""
    work = _work_links(record)
    live = [link for link in work if _live(link)]
    belongs = [row for row in owed_rows if row_belongs(
        row, record, chat_id=chat_id, thread_id=thread_id, home_chat_id=home_chat_id)]
    needs_you = bool(admin_needed) or any(
        str(_value(row, "debtor", "") or "").strip().lower() == ADMIN
        for row in belongs)
    blocked = any(str(link.get("phase") or "").strip().lower() == "blocked"
                  or bool(link.get("blocked_on")) for link in live)
    waiting = blocked or any(
        str(_value(row, "debtor", "") or "").strip().lower() != ADMIN
        for row in belongs)
    if needs_you:
        state = NEEDS_YOU
    elif running:
        state = WORKING
    elif waiting:
        state = WAITING
    elif work and not live:
        state = FINISHED
    else:
        state = IDLE
    activity = _epoch(record.get("last_activity"))
    if activity is None:
        activity = fallback_activity
    age = max(0.0, float(now) - float(activity)) if activity is not None else None
    return {
        "state": state,
        "open_issues": open_issue_numbers(record),
        "activity": activity,
        "age_seconds": age,
    }


def age_label(seconds: Optional[float]) -> str:
    """A short human age for the activity column: ``12m ago``, ``3h ago``, ``2d ago``."""
    if seconds is None:
        return "unknown"
    value = max(0.0, float(seconds))
    if value < 90:
        return f"{max(1, int(round(value)))}s ago"
    if value < 5400:
        return f"{max(1, int(round(value / 60.0)))}m ago"
    if value < 172800:
        return f"{max(1, int(round(value / 3600.0)))}h ago"
    return f"{max(1, int(round(value / 86400.0)))}d ago"


def _button_text(entry: Mapping[str, Any], issues: str, age: str) -> str:
    state = str(entry.get("state") or IDLE)
    title = str(entry.get("title") or "").strip()
    # Keep the state and the title first; trim to Telegram's button-label budget.
    room = 64 - len(state) - len(issues) - len(age) - 9
    if room < 6:
        room = 6
    if len(title) > room:
        title = title[:max(1, room - 1)].rstrip() + "…"
    text = f"{state} · {title} · {issues} · {age}"
    if len(text) > 64:
        text = text[:63].rstrip() + "…"
    return text


def render_view(project: str, open_entries: Sequence[Mapping[str, Any]],
                archived_entries: Sequence[Mapping[str, Any]], *,
                archived_count: int, mode: str, page: int,
                home_chat_id: Optional[int]) -> Tuple[str, List[List[Dict[str, Any]]]]:
    """The list/archived view text and inline keyboard, edited into the pinned message."""
    pkey = str(project or "")
    archived_mode = mode == MODE_ARCHIVED
    entries = list(archived_entries if archived_mode else open_entries)
    pages = max(1, int(math.ceil(len(entries) / float(PAGE_SIZE))))
    current = max(0, min(int(page), pages - 1))
    chunk = entries[current * PAGE_SIZE:(current + 1) * PAGE_SIZE]
    if archived_mode:
        head = (f"Archived topics in project '{pkey}' — {len(entries)} · "
                f"page {current + 1}/{pages}")
        if not chunk:
            head += "\nNo archived topics."
    else:
        head = (f"Topics in project '{pkey}' — {len(open_entries)} open · "
                f"page {current + 1}/{pages}")
        if not chunk:
            head += "\nNo open topics."
    lines = [head]
    rows: List[List[Dict[str, Any]]] = []
    for entry in chunk:
        issues = ", ".join(entry.get("open_issues") or ()) or "no open issues"
        age = age_label(entry.get("age_seconds"))
        state = str(entry.get("state") or IDLE)
        title = str(entry.get("title") or "")
        lines.append(f"- {state} · {title} · {issues} · active {age}")
        label = _button_text(entry, issues, age)
        button: Dict[str, Any] = {"text": label}
        url = str(entry.get("url") or "").strip()
        if url:
            button["url"] = url
        else:
            button["callback_data"] = callback(mode, pkey, current)
        rows.append([button])
    if pages > 1:
        nav: List[Dict[str, Any]] = []
        if current > 0:
            nav.append({"text": "◀ Prev",
                        "callback_data": callback(mode, pkey, current - 1)})
        nav.append({"text": f"{current + 1}/{pages}",
                    "callback_data": callback(mode, pkey, current)})
        if current + 1 < pages:
            nav.append({"text": "Next ▶",
                        "callback_data": callback(mode, pkey, current + 1)})
        rows.append(nav)
    if archived_mode:
        rows.append([{"text": BUTTON_LABEL, "callback_data": callback(MODE_OPEN, pkey, 0)}])
    else:
        lines.append(f"Archived ({int(archived_count)})")
        rows.append([
            {"text": BUTTON_LABEL, "callback_data": callback(MODE_OPEN, pkey, 0)},
            {"text": f"Archived ({int(archived_count)})",
             "callback_data": callback(MODE_ARCHIVED, pkey, 0)},
        ])
    return "\n".join(lines), rows
