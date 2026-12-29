"""Admin-opened topic cards: NEW_TOPIC suggestions and General request choices (#815).

No bot opens a topic. A model reply starting ``NEW_TOPIC: <title>`` posts a suggestion card in
the same topic; the transport answers a person's request in General itself, with one button
per active project and one for an orphan topic. Nothing opens until the admin taps Open.

Telegram's callback_data is limited to 64 bytes, so the buttons carry only a short card id
(``ntc:open:<id>``, ``ntc:dismiss:<id>``, ``ntc:pick:<id>:<index>``). The title, project, brief
and source topic live in the card state file beside the bot's other state, so a card still
works after a restart.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

#: The callback-data prefix, so a button from another keyboard is ignored rather than parsed.
PREFIX = "ntc:"

#: Card kinds.
SUGGESTION = "suggestion"
GENERAL = "general"
#: #827 / #531: a General card listing new monitored items, and the baseline backlog card.
MONITOR = "monitor"
BACKLOG = "backlog"
#: #967 / #971: new GitHub items await the admin's Approve or Dismiss.
APPROVAL = "approval"
#: #948: a NEW_TOPIC whose title names an item already linked in another topic.
CHOICE = "choice"
#: #950: the coordinator's Admin owed summary card in Admin inbox.
OWED = "owed"
#: #949: move-item refusal card and admin-initiated 3-step move picker card.
MOVE = "move"
MOVE_PICK = "move_pick"
#: #979: existing issues with two open work links; the admin picks which topic keeps each.
DUPLICATES = "duplicates"
#: #980: an approved item waiting for a topic: pick an existing topic or open a new one.
TOPIC_PICK = "topic_pick"
#: #1021: one home message listing the topics archived in a run, with Undo per topic.
ARCHIVED = "archived"

#: Per-item states that mean the item no longer needs a decision (and has no button).
FINISHED_ITEM_STATES = ("approved", "dismissed", "closed", "merged")

#: Card states.
OPEN = "open"
OPENED = "opened"
DISMISSED = "dismissed"
HANDLED = "handled"

OPEN_LABEL = "Open"
APPROVE_LABEL = "Approve"
APPROVE_ALL_LABEL = "Approve all"
DISMISS_LABEL = "Dismiss"
ORPHAN_LABEL = "Orphan topic"
OPEN_TOPIC_LABEL = "Open topic"
OPEN_NEW_TOPIC_LABEL = "Open new topic"
CHOOSE_TOPIC_LABEL = "Choose topic"
STAY_HERE_LABEL = "Stay here"
TRIAGE_LABEL = "Triage backlog"
IGNORE_LABEL = "Ignore"
REFRESH_LABEL = "🔄 Refresh"
MOVE_HERE_LABEL = "Move here"
LINK_REF_LABEL = "Link as reference"
LEAVE_THERE_LABEL = "Leave it there"
MOVE_CONFIRM_LABEL = "Confirm move"
MOVE_LABEL = "Move"
UNDO_LABEL = "Undo"
CANCEL_LABEL = "Cancel"
KEEP_LABEL = "Keep in"
#: The button label for a project choice on a General card.
PICK_LABEL = "project"
#: The pick value that names an orphan topic (no project).
ORPHAN_CHOICE = "o"

#: Telegram's limit on one button's callback data.
MAX_CALLBACK_BYTES = 64


@dataclass
class Card:
    """One posted topic card and the state needed to open its topic after a tap."""

    id: str
    kind: str
    chat_id: int
    thread_id: Optional[int] = None
    message_id: Optional[int] = None
    title: str = ""
    brief: str = ""
    #: The suggestion's chosen project key, or "" for an orphan topic.
    project: str = ""
    #: A General card's project choices, in button order (keys); orphan is appended.
    projects: List[str] = field(default_factory=list)
    #: The source message and its author, so the opened topic can post the request and copy
    #: the source plan. ``chat_id``/``thread_id`` above are where the card itself was posted.
    source_chat_id: Optional[int] = None
    source_thread_id: Optional[int] = None
    source_message_id: Optional[int] = None
    source_text: str = ""
    author_id: Optional[int] = None
    author_username: str = ""
    author_is_bot: bool = False
    state: str = OPEN
    opened_thread_id: Optional[int] = None
    opened_name: str = ""
    created_at: float = 0.0
    #: The Telegram user id of whoever was shown the card (the admin's, for the record).
    opened_by: Optional[int] = None
    #: #827 / #531: monitoring cards carry the project repo, the listed items and their
    #: rendered card text; a backlog card also carries the two open counts.
    repo: str = ""
    items: List[str] = field(default_factory=list)
    text: str = ""
    issue_count: int = 0
    pr_count: int = 0
    #: #948: existing linked topic offered by a CHOICE card.
    target_chat_id: Optional[int] = None
    target_thread_id: Optional[int] = None
    target_title: str = ""
    #: #950: origin-topic pointer message id when the card was routed to Admin inbox.
    pointer_message_id: Optional[int] = None
    #: #1039: the text-only fallback posted when the buttons could not be sent; retired once
    #: the card itself is posted.
    fallback_message_id: Optional[int] = None
    #: #949: atomic item-move card fields.
    ref: str = ""
    move_stage: str = ""
    move_choices: List[str] = field(default_factory=list)
    expected_phase: str = ""
    turn_running: bool = False
    #: #971: per-item decision state on an approval card (item index -> approved/dismissed/
    #: closed/merged; finished items lose their buttons).
    item_states: Dict[str, str] = field(default_factory=dict)
    #: #1020: per-item routed result (item index -> topic id, title, link, reason).
    item_results: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: #979: duplicate-work-link rows: {key, ref, label, topics: [{id,title}], resolved}.
    dupes: List[Dict[str, Any]] = field(default_factory=list)
    #: #980: an approval card created while the project's home_coordination is on.
    home_coordination: bool = False
    #: #983: the bot that posted this card (local state, not trustable from the store).
    owner: str = ""
    #: #1006: the approval card this topic-pick card belongs to, so its inbox link is one.
    parent_card_id: str = ""
    #: #1071: a card listing a tracking issue offers "Approve all" for the items shown.
    approve_all: bool = False

    @property
    def is_open(self) -> bool:
        return self.state == OPEN


def new_id() -> str:
    """A short card id: 10 hex characters, enough to name one card and fit callback_data."""
    return secrets.token_hex(5)


def callback_data(action: str, card_id: str, choice: str = "") -> str:
    """The callback data for one card button, always inside Telegram's 64-byte budget."""
    if action in ("pick", "mv_item", "mv_tgt", "approve", "dismiss", "dup",
                  "choose", "tpick", "move", "undo") and choice != "":
        return f"{PREFIX}{action}:{card_id}:{choice}"
    return f"{PREFIX}{action}:{card_id}"


def parse_callback(data: str) -> Optional[Tuple[str, str, str]]:
    """``(action, card_id, choice)`` for a topic-card button, else None."""
    text = str(data or "")
    if not text.startswith(PREFIX):
        return None
    parts = text[len(PREFIX):].split(":")
    if len(parts) == 2 and parts[0] in (
            "open", "dismiss", "approve", "approve_all", "continue", "stay", "refresh",
            "mv_go", "mv_ref") and parts[1]:
        return parts[0], parts[1], ""
    if len(parts) == 3 and parts[0] in (
            "pick", "mv_item", "mv_tgt", "approve", "dismiss", "dup",
            "choose", "tpick", "move", "undo") and parts[1] and parts[2]:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2 and parts[0] in ("triage", "ignore") and parts[1]:
        return parts[0], parts[1], ""
    return None


def too_long(data: str) -> bool:
    return len(str(data).encode("utf-8")) > MAX_CALLBACK_BYTES


def render_suggestion(card: Card, alias: str) -> str:
    """The suggestion card body: who asks for which topic, in which project."""
    where = f"in {card.project}" if card.project else "with no project"
    lines = [f"{alias or 'The agent'} suggests a topic «{card.title}» {where}."]
    brief = " ".join((card.brief or "").split())
    if brief:
        lines.append("Brief: " + (brief[:240] + "…" if len(brief) > 240 else brief))
    if card.state == OPEN:
        lines.append(f"Nothing opens until you tap {OPEN_LABEL}.")
    return "\n".join(lines)


def render_choice(card: Card, alias: str) -> str:
    """The #948 choice card body when the title's item is already linked elsewhere."""
    target = card.target_title or (f"topic {card.target_thread_id}" if card.target_thread_id else "another topic")
    lines = [
        f"{alias or 'The agent'} asked for topic «{card.title}», "
        f"which is already linked in «{target}»."
    ]
    brief = " ".join((card.brief or "").split())
    if brief:
        lines.append("Brief: " + (brief[:240] + "…" if len(brief) > 240 else brief))
    if card.state == OPEN:
        lines.append("Nothing is posted, opened, or run until you choose.")
    return "\n".join(lines)


def render_topic_pick(card: Card) -> str:
    """The #980 card: an approved item needs a topic (or use the one it already has)."""
    from swarmly.github.monitor_text import safe_title
    item = safe_title((card.title or card.ref or "Item").strip())
    if card.move_stage == "existing":
        target = safe_title((card.target_title or "a topic").strip())
        return (f"{item} is already open work in «{target}». Use that topic or open a new "
                "one?")
    lines = [f"{item} is approved and waiting for a topic. Choose a topic or open a new one:"]
    for title in card.projects or ():
        lines.append(f"- «{safe_title(str(title).strip())}»")
    return "\n".join(lines)


def render_move(card: Card) -> str:
    """The #949 refusal move card body."""
    from swarmly.github.monitor_text import safe_title
    item = safe_title((card.title or card.ref or "Item").strip())
    old_t = safe_title((card.source_text or "another topic").strip())
    lines = [f"{item} is open work in «{old_t}»."]
    if card.target_title:
        lines.append(f"Requested in «{safe_title(card.target_title)}».")
    if card.turn_running:
        lines.append(f"⚠️ A turn is currently running in «{old_t}».")
    if card.state == OPEN:
        lines.append("Nothing changes until you choose.")
    return "\n".join(lines)


def render_move_pick(card: Card) -> str:
    """The #949 admin-initiated 3-step move card body."""
    from swarmly.github.monitor_text import safe_title
    src_t = safe_title((card.source_text or "this topic").strip())
    item = safe_title((card.title or card.ref or "item").strip())
    if card.move_stage == "pick_target":
        return f"Move {item} from «{src_t}» to which topic?"
    if card.move_stage == "confirm":
        tgt_t = safe_title((card.target_title or "target topic").strip())
        lines = [f"Move {item} from «{src_t}» to «{tgt_t}»?"]
        if card.turn_running:
            lines.append(f"⚠️ A turn is currently running in «{src_t}».")
        return "\n".join(lines)
    return f"Choose a work item to move from «{src_t}»:"


def render_duplicates(card: Card) -> str:
    """The #979 card listing issues with more than one open work link."""
    lines = ["Some issues have more than one open work link. Pick the topic that keeps each:"]
    for row in card.dupes or ():
        label = duplicate_item_label(row)
        resolved = row.get("resolved")
        names = []
        for topic in row.get("topics") or ():
            title = str(topic.get("title") or topic.get("id") or "topic").strip()
            mark = " (kept)" if resolved is not None and int(resolved) == int(topic.get("id", 0)) else ""
            names.append(f"«{title}»{mark}")
        line = f"{label}: " + ", ".join(names)
        lines.append(line)
    if card.state == OPEN:
        lines.append("Each tap keeps that topic and leaves the other links as references.")
    return "\n".join(lines)


def render_archive_summary(card: Card) -> str:
    """The #1021 card: what the home coordinator archived and why, with Undo per topic."""
    from swarmly.github.monitor_text import safe_title
    results = getattr(card, "item_results", None) or {}
    lines: List[str] = []
    archived = 0
    for index, raw in enumerate(card.items or ()):
        key = str(index)
        info = results.get(key) if isinstance(results.get(key), dict) else {}
        tid = info.get("topic_id") or raw or index
        title = safe_title(str(info.get("title") or raw or f"topic {tid}"))
        state = str((card.item_states or {}).get(key) or "archived")
        if state == "restored":
            lines.append(f"- «{title}» (topic {tid}) — restored.")
            continue
        archived += 1
        reason = safe_title(str(info.get("reason") or "").strip(), limit=240)
        line = f"- «{title}» (topic {tid}) — archived"
        if reason:
            line += f": {reason}"
        line += "."
        lines.append(line)
    head = card.title or "Archived topics"
    if archived:
        head += f" ({archived})"
    if not lines:
        lines.append("- none")
    lines.append("Tap Undo to restore a topic; nothing was deleted.")
    return head + "\n" + "\n".join(lines)


def render_general(card: Card) -> str:
    """The General reply body: setup-only, with the request's topic choices below."""
    return ("General is for setup. Open a topic with /topic new <title> [project], "
            "or pick one below for this request.")


def render_monitor(card: Card) -> str:
    """The General card for new monitored items: the text built by the watcher."""
    text = (card.text or card.title or "").strip()
    return text or f"New GitHub items in {card.project}: " + ", ".join(card.items)


def _approval_status_lines(card: Card) -> List[str]:
    """Per-item routing status/result lines shown after the card body (#1020)."""
    from swarmly.github.monitor_text import safe_title
    results = getattr(card, "item_results", None) or {}
    out: List[str] = []
    for index, raw in enumerate(card.items or ()):
        key = str(index)
        state = str((card.item_states or {}).get(key) or "")
        result = results.get(key) if isinstance(results.get(key), dict) else None
        label = item_ref(raw) or safe_title(str(raw or "item").strip())[:40]
        if result:
            title = safe_title(str(result.get("title") or
                                   f"topic {result.get('topic_id', '')}"))
            link = str(result.get("link") or "").strip()
            reason = safe_title(str(result.get("reason") or "").strip(), limit=240)
            line = f"✅ {label} is now worked in «{title}»"
            if link:
                line += f" ({link})"
            if reason:
                line += f", because {reason}"
            line += "."
            if line not in out:
                out.append(line)
        elif state == "approved" and getattr(card, "home_coordination", False):
            line = f"⏳ {label}: the home coordinator is choosing a topic."
            if line not in out:
                out.append(line)
    return out


def render_approval(card: Card) -> str:
    """The #967 approval card body: new GitHub items waiting for the admin."""
    text = (card.text or "").strip()
    if not text:
        text = (f"{len(card.items)} new GitHub item(s) in {card.project} need approval: "
                + ", ".join(card.items))
    extra = _approval_status_lines(card)
    return text + ("\n\n" + "\n".join(extra) if extra else "")


def render_backlog(card: Card) -> str:
    """The backlog card text (#827): the two open counts and what the admin may do."""
    text = (card.text or "").strip()
    if text:
        return text
    return f"{card.project} has {card.issue_count} open issues and {card.pr_count} open PRs."


def item_ref(label: str) -> str:
    """The short ``#N`` an approval-card item label names, or ``""`` when it names none."""
    found = re.match(r"^#(\d+)\b", str(label or "").strip())
    return f"#{found.group(1)}" if found else ""


def duplicate_item_label(row: Dict[str, Any]) -> str:
    """The visible label for a duplicate-link row, always naming its issue number (#1005)."""
    from swarmly.telegram.owed import item_of
    raw = str(row.get("label") or row.get("ref") or "item").strip()
    ref = item_of(row.get("ref")) or item_of(raw)
    if ref and ref not in raw:
        return f"{ref} {raw}" if raw and raw != ref else ref
    return ref or raw


def choice_key(card: Card, choice: str) -> Optional[str]:
    """The project key a General card pick names, ``""`` for orphan, None when invalid."""
    if choice == ORPHAN_CHOICE:
        return ""
    try:
        index = int(choice)
    except (TypeError, ValueError):
        return None
    if index < 0 or index >= len(card.projects):
        return None
    return card.projects[index]


def keyboard(card: Card) -> List[List[Dict[str, Any]]]:
    """The card's buttons: Open/Dismiss for a suggestion, picks for General, and the
    monitoring card's Open topic / Dismiss or Triage backlog / Ignore (#827)."""
    if card.kind == APPROVAL:
        # #1005: every button names the item it acts on, so several items on one card stay
        # unambiguous (also after another item's row disappears). The decision pair shares a
        # row; the topic choice gets its own row so three full words and a four-digit number
        # are never squeezed into one phone-width row.
        rows: List[List[Dict[str, Any]]] = []
        if card.is_open:
            if getattr(card, "approve_all", False) \
                    and getattr(card, "home_coordination", False):
                rows.append([{
                    "text": APPROVE_ALL_LABEL,
                    "callback_data": callback_data("approve_all", card.id),
                }])
            for index, item in enumerate(card.items):
                state = str((card.item_states or {}).get(str(index)) or "")
                if state in FINISHED_ITEM_STATES:
                    continue
                ref = item_ref(item)
                suffix = f" {ref}" if ref else ""
                rows.append([
                    {"text": f"{APPROVE_LABEL}{suffix}",
                     "callback_data": callback_data("approve", card.id, str(index))},
                    {"text": f"{DISMISS_LABEL}{suffix}",
                     "callback_data": callback_data("dismiss", card.id, str(index))},
                ])
                if getattr(card, "home_coordination", False):
                    rows.append([
                        {"text": f"{CHOOSE_TOPIC_LABEL}{suffix}",
                         "callback_data": callback_data("choose", card.id, str(index))},
                    ])
        # #1020: a routed item keeps a Move button on the same card, even after the card
        # itself is handled (all items decided). Each item names its own issue number.
        results = getattr(card, "item_results", None) or {}
        if card.state != DISMISSED:
            for index, item in enumerate(card.items or ()):
                key = str(index)
                if not isinstance(results.get(key), dict):
                    continue
                state = str((card.item_states or {}).get(key) or "")
                if state in ("dismissed", "closed", "merged"):
                    continue
                ref = item_ref(item)
                suffix = f" {ref}" if ref else ""
                rows.append([{
                    "text": f"{MOVE_LABEL}{suffix}",
                    "callback_data": callback_data("move", card.id, key),
                }])
        return rows
    if not card.is_open:
        return []
    if card.kind == ARCHIVED:
        rows: List[List[Dict[str, Any]]] = []
        results = getattr(card, "item_results", None) or {}
        for index, raw in enumerate(card.items or ()):
            key = str(index)
            if str((card.item_states or {}).get(key) or "") == "restored":
                continue
            info = results.get(key) if isinstance(results.get(key), dict) else {}
            tid = info.get("topic_id") or raw or key
            rows.append([{
                "text": f"{UNDO_LABEL} #{tid}",
                "callback_data": callback_data("undo", card.id, key),
            }])
        return rows
    if card.kind == GENERAL:
        rows = [[{"text": key, "callback_data": callback_data("pick", card.id, str(i))}]
                for i, key in enumerate(card.projects)]
        rows.append([{"text": ORPHAN_LABEL,
                      "callback_data": callback_data("pick", card.id, ORPHAN_CHOICE)}])
        return rows
    if card.kind == BACKLOG:
        return [[
            {"text": TRIAGE_LABEL, "callback_data": callback_data("triage", card.id)},
            {"text": IGNORE_LABEL, "callback_data": callback_data("ignore", card.id)},
        ]]
    if card.kind == MONITOR:
        return [[
            {"text": OPEN_TOPIC_LABEL, "callback_data": callback_data("open", card.id)},
            {"text": DISMISS_LABEL, "callback_data": callback_data("dismiss", card.id)},
        ]]
    if card.kind == OWED:
        return [[{"text": REFRESH_LABEL, "callback_data": callback_data("refresh", card.id)}]]
    if card.kind == MOVE:
        return [
            [
                {"text": MOVE_HERE_LABEL, "callback_data": callback_data("mv_go", card.id)},
                {"text": LINK_REF_LABEL, "callback_data": callback_data("mv_ref", card.id)},
            ],
            [{"text": LEAVE_THERE_LABEL, "callback_data": callback_data("dismiss", card.id)}],
        ]
    if card.kind == MOVE_PICK:
        from swarmly.github.monitor_text import safe_title
        rows: List[List[Dict[str, Any]]] = []
        if card.move_stage == "pick_target":
            for i, label in enumerate(card.projects):
                short = safe_title(label.strip())[:40]
                rows.append([{"text": f"«{short}»",
                              "callback_data": callback_data("mv_tgt", card.id, str(i))}])
        elif card.move_stage == "confirm":
            rows.append([
                {"text": MOVE_CONFIRM_LABEL, "callback_data": callback_data("mv_go", card.id)},
                {"text": CANCEL_LABEL, "callback_data": callback_data("dismiss", card.id)},
            ])
            return rows
        else:
            for i, label in enumerate(card.items):
                short = safe_title(label.strip())[:40]
                rows.append([{"text": short,
                              "callback_data": callback_data("mv_item", card.id, str(i))}])
        rows.append([{"text": CANCEL_LABEL, "callback_data": callback_data("dismiss", card.id)}])
        return rows
    if card.kind == DUPLICATES:
        from swarmly.github.monitor_text import safe_title
        rows: List[List[Dict[str, Any]]] = []
        from swarmly.telegram.owed import item_of
        for i, row in enumerate(card.dupes or ()):
            if row.get("resolved") is not None:
                continue
            label = safe_title(duplicate_item_label(row))
            issue = item_of(row.get("ref")) or item_ref(label) or label[:24]
            for j, topic in enumerate(row.get("topics") or ()):
                short = safe_title(str(topic.get("title") or f"topic {topic.get('id')}"))[:32]
                rows.append([{
                    "text": f"{KEEP_LABEL} «{short}» {issue}",
                    "callback_data": callback_data("dup", card.id, f"{i}-{j}"),
                }])
        if rows:
            rows.append([{"text": DISMISS_LABEL,
                          "callback_data": callback_data("dismiss", card.id)}])
        return rows
    if card.kind == TOPIC_PICK:
        from swarmly.github.monitor_text import safe_title
        rows: List[List[Dict[str, Any]]] = []
        for i, label in enumerate(card.projects or ()):
            short = safe_title(str(label or "").strip())[:40]
            rows.append([{"text": f"Use «{short}»",
                          "callback_data": callback_data("tpick", card.id, str(i))}])
        rows.append([{"text": OPEN_NEW_TOPIC_LABEL,
                      "callback_data": callback_data("tpick", card.id, "n")}])
        rows.append([{"text": CANCEL_LABEL,
                      "callback_data": callback_data("dismiss", card.id)}])
        return rows
    if card.kind == CHOICE:
        rows: List[List[Dict[str, Any]]] = []
        if card.target_thread_id is not None:
            from swarmly.github.monitor_text import safe_title
            short_target = safe_title(
                (card.target_title or f"topic {card.target_thread_id}").strip())
            if len(short_target) > 32:
                short_target = short_target[:31] + "…"
            rows.append([{
                "text": f'Continue in "{short_target}"',
                "callback_data": callback_data("continue", card.id),
            }])
        rows.append([
            {"text": OPEN_NEW_TOPIC_LABEL, "callback_data": callback_data("open", card.id)},
            {"text": STAY_HERE_LABEL, "callback_data": callback_data("stay", card.id)},
        ])
        return rows
    return [[
        {"text": OPEN_LABEL, "callback_data": callback_data("open", card.id)},
        {"text": DISMISS_LABEL, "callback_data": callback_data("dismiss", card.id)},
    ]]


def card_to_dict(card: Card) -> Dict[str, Any]:
    return {
        "id": card.id, "kind": card.kind, "chat_id": card.chat_id,
        "thread_id": card.thread_id, "message_id": card.message_id,
        "title": card.title, "brief": card.brief, "project": card.project,
        "projects": list(card.projects),
        "source_chat_id": card.source_chat_id, "source_thread_id": card.source_thread_id,
        "source_message_id": card.source_message_id, "source_text": card.source_text,
        "author_id": card.author_id, "author_username": card.author_username,
        "author_is_bot": card.author_is_bot, "state": card.state,
        "opened_thread_id": card.opened_thread_id, "opened_name": card.opened_name,
        "created_at": card.created_at, "opened_by": card.opened_by,
        "repo": card.repo, "items": list(card.items), "text": card.text,
        "issue_count": card.issue_count, "pr_count": card.pr_count,
        "target_chat_id": card.target_chat_id,
        "target_thread_id": card.target_thread_id,
        "target_title": card.target_title,
        "pointer_message_id": card.pointer_message_id,
        "fallback_message_id": card.fallback_message_id,
        "ref": card.ref,
        "move_stage": card.move_stage,
        "move_choices": list(card.move_choices),
        "expected_phase": card.expected_phase,
        "turn_running": card.turn_running,
        "item_states": dict(card.item_states or {}),
        "item_results": {str(k): dict(v) for k, v in (card.item_results or {}).items()
                         if isinstance(v, dict)},
        "dupes": [dict(row) for row in (card.dupes or ())],
        "home_coordination": bool(card.home_coordination),
        "owner": str(card.owner or ""),
        "parent_card_id": str(card.parent_card_id or ""),
        "approve_all": bool(card.approve_all),
    }


def card_from_dict(row: Any) -> Optional[Card]:
    if not isinstance(row, dict):
        return None
    try:
        card_id = str(row.get("id") or "").strip()
        kind = str(row.get("kind") or "").strip()
        if not card_id or kind not in (
                SUGGESTION, GENERAL, MONITOR, BACKLOG, APPROVAL, CHOICE, OWED, MOVE,
                MOVE_PICK, DUPLICATES, TOPIC_PICK, ARCHIVED):
            return None
        chat_id = int(row.get("chat_id") or 0)
        if not chat_id:
            return None
        projects = row.get("projects")
        raw_item_states = row.get("item_states")
        item_states = ({str(k): str(v) for k, v in raw_item_states.items()}
                       if isinstance(raw_item_states, dict) else {})
        raw_dupes = row.get("dupes")
        dupes = [dict(d) for d in raw_dupes if isinstance(d, dict)] \
            if isinstance(raw_dupes, list) else []
        raw_results = row.get("item_results")
        item_results = ({str(k): dict(v) for k, v in raw_results.items()
                         if isinstance(v, dict)}
                        if isinstance(raw_results, dict) else {})
        return Card(
            id=card_id,
            kind=kind,
            chat_id=chat_id,
            thread_id=(int(row["thread_id"]) if row.get("thread_id") is not None else None),
            message_id=(int(row["message_id"]) if row.get("message_id") is not None else None),
            title=str(row.get("title") or ""),
            brief=str(row.get("brief") or ""),
            project=str(row.get("project") or ""),
            projects=[str(key) for key in (projects or ()) if str(key)],
            source_chat_id=(int(row["source_chat_id"])
                            if row.get("source_chat_id") is not None else None),
            source_thread_id=(int(row["source_thread_id"])
                              if row.get("source_thread_id") is not None else None),
            source_message_id=(int(row["source_message_id"])
                               if row.get("source_message_id") is not None else None),
            source_text=str(row.get("source_text") or ""),
            author_id=(int(row["author_id"]) if row.get("author_id") is not None else None),
            author_username=str(row.get("author_username") or ""),
            author_is_bot=bool(row.get("author_is_bot")),
            state=str(row.get("state") or OPEN),
            opened_thread_id=(int(row["opened_thread_id"])
                              if row.get("opened_thread_id") is not None else None),
            opened_name=str(row.get("opened_name") or ""),
            created_at=float(row.get("created_at") or 0.0),
            opened_by=(int(row["opened_by"]) if row.get("opened_by") is not None else None),
            repo=str(row.get("repo") or ""),
            items=[str(item) for item in (row.get("items") or ()) if str(item)],
            text=str(row.get("text") or ""),
            issue_count=int(row.get("issue_count") or 0),
            pr_count=int(row.get("pr_count") or 0),
            target_chat_id=(int(row["target_chat_id"])
                            if row.get("target_chat_id") is not None else None),
            target_thread_id=(int(row["target_thread_id"])
                              if row.get("target_thread_id") is not None else None),
            target_title=str(row.get("target_title") or ""),
            pointer_message_id=(int(row["pointer_message_id"])
                                if row.get("pointer_message_id") is not None else None),
            fallback_message_id=(int(row["fallback_message_id"])
                                 if row.get("fallback_message_id") is not None else None),
            ref=str(row.get("ref") or ""),
            move_stage=str(row.get("move_stage") or ""),
            move_choices=[str(c) for c in (row.get("move_choices") or ()) if str(c)],
            expected_phase=str(row.get("expected_phase") or ""),
            turn_running=bool(row.get("turn_running")),
            item_states=item_states,
            item_results=item_results,
            dupes=dupes,
            home_coordination=bool(row.get("home_coordination", False)),
            owner=str(row.get("owner") or ""),
            parent_card_id=str(row.get("parent_card_id") or ""),
            approve_all=bool(row.get("approve_all", False)),
        )
    except (TypeError, ValueError):
        return None
