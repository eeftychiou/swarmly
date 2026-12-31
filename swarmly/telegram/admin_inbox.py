"""#1006 Admin inbox: one short link per outstanding admin action, nothing else.

The full card (with its buttons) stays in the topic it belongs to: the project's home topic
for new GitHub items, the PR's own topic for protected-path approvals, the requesting topic
for move cards, the source topic for topic-choice cards. The Admin inbox holds only one short
message per outstanding action, linking to that card, and it is deleted as soon as the action
is complete. A card with no topic of its own (a quarantine release) stays in the Admin inbox
as a full card and is deleted once acted on.

Pure text and link helpers; the channel owns state, posting, editing and deleting.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Optional

from swarmly.github.monitor_text import safe_title
from swarmly.telegram.topic_open import topic_link

#: Longest GitHub title shown on an inbox link line.
MAX_TITLE = 80

_ITEM = re.compile(r"^#(\d+)\s*(.*?)(?:\s*\((issue|pr|PR)\))?\s*$")


def message_link(chat_id: Optional[int], thread_id: Optional[int],
                 message_id: Optional[int]) -> str:
    """A t.me link to one message in a topic (or the topic when the id is unknown)."""
    try:
        chat = int(chat_id or 0)
    except (TypeError, ValueError):
        chat = 0
    if not chat:
        return ""
    if thread_id is not None:
        base = topic_link(chat, int(thread_id))
        if message_id is not None:
            return f"{base}/{int(message_id)}"
        return base
    if message_id is not None:
        return topic_link(chat, int(message_id))
    return ""


def parse_item(line: str) -> Optional[Dict[str, Any]]:
    """``{number, title, kind}`` for a card item line like ``#1005 Title (issue)``."""
    text = str(line or "").strip()
    match = _ITEM.match(text)
    if match is None:
        return None
    raw_kind = str(match.group(3) or "issue").strip().lower()
    return {
        "number": int(match.group(1)),
        "title": safe_title(match.group(2).strip()),
        "kind": "pr" if raw_kind == "pr" else "issue",
    }


def _short_title(title: str) -> str:
    clean = safe_title(str(title or "").strip())
    if len(clean) > MAX_TITLE:
        clean = clean[:MAX_TITLE - 1].rstrip() + "…"
    return clean


def item_phrase(project: str, line: str, *, action: str = "approve") -> str:
    """One inbox line naming the project, item number, title and what is needed."""
    proj = safe_title(str(project or "").strip())
    prefix = f"{proj} " if proj else ""
    parsed = parse_item(line)
    if parsed is None:
        title = _short_title(line)
        return f"{prefix}{action} {title}".strip() if title else proj
    kind_word = "PR" if parsed["kind"] == "pr" else "issue"
    title = _short_title(parsed["title"])
    phrase = f'{prefix}#{parsed["number"]}: {action} new {kind_word}'
    return f'{phrase} "{title}"' if title else phrase


def card_link_text(project: str, items: Iterable[str], url: str, *,
                   action: str = "approve") -> str:
    """The inbox message body: one line per open item, then the link to the full card."""
    lines = [item_phrase(project, item, action=action)
             for item in items if str(item).strip()]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    body = "\n".join(lines)
    return f"{body}\n{url}" if url else body


def action_link_text(project: str, action: str, what: str, url: str) -> str:
    """A one-line inbox body for a non-approval action (move, topic choice, …)."""
    proj = safe_title(str(project or "").strip())
    prefix = f"{proj} " if proj else ""
    clean = safe_title(str(what or "").strip())
    body = f"{prefix}{action}: {clean}".strip() if clean else f"{prefix}{action}".strip()
    return f"{body}\n{url}" if url else body


def approval_action_text(request: Any, url: str, *, project: str = "",
                         state: str = "") -> str:
    """The inbox line for a protected-path approval card.

    *state* is the shared request's state (#1091): once it is ``ready`` the line says so;
    an open waiting request says it is waiting; no state keeps the older line verbatim.
    """
    repo = str(getattr(request, "repo", "") or "").strip()
    number = int(getattr(request, "number", 0) or 0)
    short = _short_title(getattr(request, "title", "") or getattr(request, "subject", "") or "")
    phrase = "approve protected-path push"
    if state == "ready":
        phrase = "ready for your approval — protected-path push"
    elif state in ("waiting", "conflict"):
        phrase = "approve protected-path push — waiting for checks"
    if number:
        head = f"{repo} #{number}: {phrase}"
        if short:
            head = f'{head} "{short}"'
    else:
        branch = safe_title(str(getattr(request, "branch", "") or "").strip())
        head = f"{repo} {branch or 'commit'}: {phrase}"
    sha = str(getattr(request, "short", "") or "")
    if sha:
        head = f"{head} ({sha})"
    proj = safe_title(str(project or "").strip())
    if proj:
        head = f"{proj} {head}"
    return f"{head}\n{url}" if url else head


def owed_text(summary: str, url: str = "", *, project: str = "") -> str:
    """The inbox line for one admin owed row, naming its project and linking to where needed."""
    clean = safe_title(str(summary or "").strip())
    body = f"Admin action: {clean}" if clean else "Admin action"
    proj = safe_title(str(project or "").strip())
    if proj:
        body = f"{proj} {body}"
    return f"{body}\n{url}" if url else body


def card_action(card_id: str) -> str:
    """The inbox-link registry key for a topic card."""
    return f"card:{str(card_id).strip()}"


def approval_action(card_key: str) -> str:
    """The inbox-link registry key for an approval card (keyed by the commit/event)."""
    return f"approval:{str(card_key).strip()}"


def owed_action(row_id: str) -> str:
    """The inbox-link registry key for one admin owed row."""
    return f"owed:{str(row_id).strip()}"


def is_link_record(value: Any) -> bool:
    return isinstance(value, dict) and bool(value.get("inbox_chat_id"))
