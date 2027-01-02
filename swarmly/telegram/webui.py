"""The live swarm dashboard as a local web page (issue #240, slice 1).

The pinned Telegram card (#117, #241) answers "what is the swarm doing" in one message that
is edited in place. This module answers the same question in a page: the transport that holds
the lease serves it on the loopback, and the page polls one small JSON endpoint every few
seconds. No model turn is involved on either side.

Three rules decide the shape, the same three the card keeps.

**A status, not a leak.** Every field here is picked by *name* out of the records the
transport already holds, so a snapshot or usage row carrying a chat id, a thread id, a token
or a path shows none of them. A discussion appears as its ``tg-…`` token, never an id. The
page has no external references at all -- no CDN, no font host, no analytics -- so it works on
a LAN with no route out, and nothing in it can call home.

**Unknown stays unknown.** A number the runtime never reported is ``null`` in the JSON and
``?`` on the page; it is never summed as a zero. A total says how many rows reported one.

**One write, and only while this bot holds the lease.** The server answers ``GET``/``HEAD``
for the page and its state, and one ``POST`` -- ``/api/action``, the control centre's write
path (#342) -- which is refused unless it carries a verified admin Mini App ``initData``, or,
when the desk wires its own ``authorize`` hook, that desk's loopback token (§9). Everything
else is a ``404`` or a ``405``. It binds ``127.0.0.1``, so
nothing off the host can reach it; slice 2 (a Telegram Mini App over HTTPS) is where an
address becomes a decision, and that decision is the admin's.

The page carries the swarm (one card per bot), the lease and the round, the open debts, and
-- since #332 -- the topic registry: one card per open work topic, read from the same
``topic/<id>`` records ``/topics`` reads, so a ``PHASE:`` change shows on the next poll.

The page itself is one string with its styles and script inline -- self-contained, phone-width
first, light and dark by ``prefers-color-scheme`` -- ready to be the Mini App's page unchanged.
"""

from __future__ import annotations

import calendar
import hashlib
import hmac
import inspect
import json
import logging
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlsplit

from swarmly.state import keys as K
from swarmly.telegram import topic_filter
from swarmly.telegram import topics_button as topics_btn
from swarmly.state.records import Profile, RecordError, Topic, as_dict
from swarmly.telegram.drift import RESET_AT as DRIFT_RESET_AT
from swarmly.telegram.projects import (normalize_topic_pair, parse_topic_members,
                                       project_members)
from swarmly.telegram.snapshot import (BUSY, DOWN, FROZEN, IDLE, PAUSED, STUCK, Snapshot)

#: One word per state, and the colour class the page paints it with (#241's vocabulary).
BADGES: Dict[str, str] = {
    BUSY: "working", IDLE: "idle", PAUSED: "paused", FROZEN: "frozen",
    STUCK: "stuck", DOWN: "down",
}

#: The paths the server knows. Anything else is a 404, and no other method is allowed.
PAGE_PATH = "/"
#: The page's own two files (#576). Same origin only: the page loads nothing from elsewhere.
STYLE_PATH = "/style.css"
SCRIPT_PATH = "/app.js"
STATE_PATH = "/state.json"

#: The one path that *writes* (#342): ``POST`` with ``{action, target?, value?, code?}``, sent
#: through the same dispatch the Telegram buttons use. Every write needs a verified admin
#: ``initData``, the loopback included: the plain local page stays read-only.
ACTION_PATH = "/api/action"

#: The most a write's body may carry: an action, a target, a value and a confirm code. A body
#: larger than this is refused unread, so a page cannot be made to buffer something huge.
MAX_BODY_BYTES = 8192
#: How long one request may stall before its handler gives up on it (#442). A client that
#: promises a body and never sends it would otherwise hold its thread for good, in the drain
#: a refusal reads before answering; and the drain happens for unauthenticated writes too.
DRAIN_TIMEOUT = 5.0
#: ``/memory``'s own view (#344): this bot's lessons, for the admin's eyes and nobody else's.
#: It asks for the verified login *always*, the loopback included -- a bot's working notes are
#: not a status field, and the plain local page stays a page about the swarm.
MEMORY_PATH = "/memory.json"

#: Where the server binds. Loopback only: the page is reached through a tunnel, not a bind
#: (#240 slice 2). The bind stays local so nothing on the network can talk to it directly.
HOST = "127.0.0.1"

logger = logging.getLogger(__name__)

#: The ``Host`` values that are always allowed. A request naming anything else is refused
#: unless the operator configured that name -- see :func:`allowed_hosts` and the DNS-rebinding
#: note in :class:`DashboardServer`. Only the IPv4 loopback is listed because that is the only
#: address the server binds; an IPv6 entry here could never match a bracketed ``Host`` and
#: would be a rule that only looks like one (review, #258).
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

#: The header a Mini App's page sends its ``initData`` in, and how long a known-good one lasts.
#: A write keeps the short window; a read gets the long one (#445) -- Telegram stamps the
#: payload once, when the app opens, so a page left open must keep polling without it going
#: dead, while a captured payload must not stay usable for a write.
INIT_HEADER = "X-Telegram-Init-Data"
INIT_MAX_AGE = 300.0
READ_MAX_AGE = 86400.0

#: What the page shows when a read is refused because the login is older than the read window.
EXPIRED_TEXT = "Session expired: close and reopen the dashboard"


# ------------------------------------------------------------------------------------
# Reading the records
# ------------------------------------------------------------------------------------


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _sum_or_none(values: Sequence[Optional[float]]) -> Optional[float]:
    """The sum of what was reported, or ``None`` when nothing was: never a made-up zero."""
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _spend(usage: Optional[Mapping[str, Any]], now: float) -> Dict[str, Any]:
    """One bot's spend today: numbers where reported, ``None`` where the runtime was silent."""
    usage = usage or {}
    quota_left = usage.get("quota_left")
    resets = usage.get("quota_resets_at")
    return {
        "turns": None if usage.get("turns") is None else int(_num(usage.get("turns"))),
        "tokens_in": (None if usage.get("tokens_in") is None
                      else int(_num(usage.get("tokens_in")))),
        "tokens_out": (None if usage.get("tokens_out") is None
                       else int(_num(usage.get("tokens_out")))),
        "cost": None if usage.get("cost_usd") is None else round(_num(usage.get("cost_usd")), 4),
        "quota_left": None if quota_left is None else int(_num(quota_left)),
        "quota_resets_in": (max(0.0, _num(resets) - now)
                            if quota_left is not None and resets else None),
    }


def bot_cards(*, now: float, snapshots: Sequence[Snapshot] = (),
              usage: Optional[Mapping[str, Mapping[str, Any]]] = None,
              roles: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
    """One card per bot, in alias order: what it is, what it is doing, what it spent.

    A record that stopped being renewed is ``down`` whatever it last said of itself (#124):
    a dead bot publishes nothing, so the age of its record is the only thing that can say it.
    """
    moment = float(now)
    usage = usage or {}
    roles = roles or {}
    newest: Dict[str, Snapshot] = {}
    for row in snapshots:
        key = str(row.alias).strip().lower()
        if key not in newest or row.at >= newest[key].at:
            newest[key] = row
    cards: List[Dict[str, Any]] = []
    for key in sorted(newest):
        row = newest[key]
        state = DOWN if (row.state == DOWN or row.is_stale(moment)) else row.state
        since = _num(row.since)
        working = state == BUSY or state == STUCK
        card: Dict[str, Any] = {
            "alias": str(row.alias),
            "role": (roles.get(row.alias) or roles.get(key) or "").strip() or None,
            "state": state,
            "badge": BADGES.get(state, "?"),
            # When the *state* began. For a bot that stopped beating that is the record's
            # age, because its own "since" is as old as the last thing it managed to say.
            "since": (max(0.0, row.age(moment)) if state == DOWN
                      else (max(0.0, moment - since) if since and since <= moment else None)),
            "model": str(row.model or "").strip() or None,
            "effort": str(row.effort or "").strip() or None,
            "max_parallel_turns": int(getattr(row, "max_parallel_turns", 1) or 1),
            "rev": str(row.rev or "").strip() or None,
            "topic": str(row.topic or "").strip() or None,
            "turn_seconds": (max(0.0, _num(row.turn_elapsed)) if working else None),
            "turn_timeout": (_num(row.turn_timeout) if working and row.turn_timeout else None),
            # #488: one row per running turn. A peer on an older rev sends none: its single
            # topic and clock make the one row it has.
            "running": ([{"topic": str(topic or "").strip() or None,
                        "seconds": max(0.0, _num(elapsed)), "silent": max(0.0, _num(silent))}
                       for topic, elapsed, silent in (row.turns or ())]
                      or [{"topic": str(row.topic or "").strip() or None,
                           "seconds": max(0.0, _num(row.turn_elapsed)),
                           "silent": max(0.0, _num(row.silent))}]) if working else [],
            "pulse_age": row.age(moment),
            "queue": int(_num(row.queue)),
            "wakes": len(row.wakes or ()),
        }
        card.update(_spend(usage.get(row.alias), moment))
        cards.append(card)
    return cards


def swarm_total(cards: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """The swarm's day: the sum of what the cards reported, and how many cards reported it."""
    def column(name: str) -> List[Optional[float]]:
        return [card.get(name) for card in cards]

    turns = column("turns")
    return {
        "bots": len(cards),
        "reported_turns": sum(1 for value in turns if value is not None),
        "turns": None if not any(value is not None for value in turns)
        else int(sum(_num(value) for value in turns if value is not None)),
        "tokens_in": _sum_or_none([value for value in column("tokens_in")]),
        "tokens_out": _sum_or_none([value for value in column("tokens_out")]),
        "cost": _sum_or_none([value for value in column("cost")]),
    }


def owed_rows(rows: Sequence[Any] = (), *, now: float) -> List[Dict[str, Any]]:
    """The open expectations, read by name: who owes what, to whom, for how long (#162)."""
    moment = float(now)
    out: List[Dict[str, Any]] = []
    for row in rows:
        opened = _num(getattr(row, "created_at", 0.0))
        deadline = _num(getattr(row, "deadline", 0.0))
        out.append({
            "item": str(getattr(row, "item", "") or "") or None,
            "kind": str(getattr(row, "kind", "") or "") or None,
            "debtor": str(getattr(row, "debtor", "") or "") or None,
            "owes": str(getattr(row, "owes", "") or "") or None,
            "waiting_on": str(getattr(row, "waiting_on", "") or "") or None,
            "head": (str(getattr(row, "head", "") or "") or "")[:7] or None,
            "topic": str(getattr(row, "topic", "") or "") or None,
            "flag": str(getattr(row, "flag", "") or "") or None,
            "stalls": int(_num(getattr(row, "stalls", 0))),
            # How long the debt has stood, and how long is left before its deadline is late.
            "open_seconds": max(0.0, moment - opened) if opened else None,
            "due_in": (deadline - moment) if deadline else None,
        })
    return out


# ------------------------------------------------------------------------------------
# The read commands' views (#344)
# ------------------------------------------------------------------------------------
#
# Every read command the bots answer in Telegram gets a view here, built from the records the
# transport already holds -- no model turn, no adapter call. Each one is picked by name, like
# the rest of the page: a record carrying a chat id, a thread id, a token or a path shows none
# of them.

#: What a view says when the thing it would read is not running: words, never an empty list
#: that would read as "there is nothing there".
NOT_READY = "this bot is not reading that right now"


def roster_view(*, cards: Sequence[Mapping[str, Any]] = (),
                peers: Sequence[Mapping[str, Any]] = (),
                coordinator: Optional[str] = None) -> Dict[str, Any]:
    """``/status`` and ``/swarm``: who is in the swarm, what each one runs, who leads.

    The bot cards are the same rows the Swarm section draws; *peers* adds what this bot knows
    about the others from its own presence table (never a live probe), and *coordinator* is the
    lease's own answer.
    """
    rows = [{
        "alias": str(card.get("alias") or ""),
        "role": card.get("role"),
        "state": card.get("state"),
        "badge": card.get("badge"),
        "model": card.get("model"),
        "effort": card.get("effort"),
        "rev": card.get("rev"),
        "topic": card.get("topic"),
        "queue": card.get("queue"),
    } for card in cards]
    seen = []
    for peer in peers:
        data = dict(peer or {})
        alias = str(data.get("alias") or "").strip()
        if not alias or any(row["alias"].lower() == alias.lower() for row in rows):
            continue
        seen.append({
            "alias": alias,
            "role": str(data.get("role") or "").strip() or None,
            # A peer's own liveness claim is not a state: its pulse is (the cards have it).
            "term": int(_num(data.get("term"))) or None,
            "rev": str(data.get("rev") or "").strip() or None,
            "frozen": bool(data.get("frozen")),
        })
    return {"ready": True, "coordinator": coordinator or None,
            "bots": rows, "peers": seen}


def _drift_bots(*, alias: str = "", decided: Optional[Mapping[str, Any]] = None,
                recent: Sequence[Mapping[str, Any]] = (),
                snapshots: Sequence[Snapshot] = (),
                cards: Sequence[Mapping[str, Any]] = ()) -> List[Dict[str, Any]]:
    """One row per bot for the Drift table across the swarm (#452).

    Peers' rows come from their beats (via snapshot: drift_score, drift_hard, drift_resets_today,
    drift_standing, drift_kind, drift_age). The serving bot uses its own ledger. A bot that
    has not reported shows reported=False.
    """
    by_alias: Dict[str, Dict[str, Any]] = {}
    serving_alias = str(alias or "").strip()
    if serving_alias:
        if decided is not None:
            newest = recent[-1] if recent else None
            by_alias[serving_alias.lower()] = {
                "alias": serving_alias,
                "reported": True,
                "score": int(_num(decided.get("score"))),
                "hard": int(_num(decided.get("hard"))),
                "resets_today": int(_num(decided.get("resets_today"))),
                "standing": ("a reset is due" if decided.get("reset")
                             else ("a reminder rides the next turn" if decided.get("remind")
                                   else "nothing due")),
                "newest_kind": (newest.get("kind") if newest else None),
                "newest_age": (newest.get("age") if newest else None),
            }
        else:
            by_alias[serving_alias.lower()] = {
                "alias": serving_alias,
                "reported": False,
                "score": None,
                "hard": None,
                "resets_today": None,
                "standing": None,
                "newest_kind": None,
                "newest_age": None,
            }

    for card in cards:
        name = str(card.get("alias") or "").strip()
        if name and name.lower() not in by_alias:
            by_alias[name.lower()] = {
                "alias": name,
                "reported": False,
                "score": None,
                "hard": None,
                "resets_today": None,
                "standing": None,
                "newest_kind": None,
                "newest_age": None,
            }

    newest_snaps: Dict[str, Snapshot] = {}
    for snap in snapshots:
        name = str(snap.alias or "").strip()
        if not name:
            continue
        key = name.lower()
        if key not in newest_snaps or snap.at >= newest_snaps[key].at:
            newest_snaps[key] = snap

    for key, snap in newest_snaps.items():
        if key == serving_alias.lower() and serving_alias and decided is not None:
            continue
        name = str(snap.alias or "").strip()
        if snap.drift_score is not None or snap.drift_standing is not None:
            by_alias[key] = {
                "alias": name,
                "reported": True,
                "score": snap.drift_score,
                "hard": snap.drift_hard,
                "resets_today": snap.drift_resets_today,
                "standing": snap.drift_standing or "nothing due",
                "newest_kind": snap.drift_kind,
                "newest_age": snap.drift_age,
            }
        elif key not in by_alias:
            by_alias[key] = {
                "alias": name,
                "reported": False,
                "score": None,
                "hard": None,
                "resets_today": None,
                "standing": None,
                "newest_kind": None,
                "newest_age": None,
            }

    return [by_alias[k] for k in sorted(by_alias)]


def drift_view(*, alias: str = "", decided: Optional[Mapping[str, Any]] = None,
               live: Sequence[Any] = (), snapshots: Sequence[Snapshot] = (),
               cards: Sequence[Mapping[str, Any]] = (), now: float = 0.0,
               limit: int = 10) -> Dict[str, Any]:
    """``/drift``: the score, where it stands, and the latest violations behind it.

    Only the kind, its weight and its age are published. Two things the ledger holds stay home:
    its ``evidence`` (the bot's own words, which can name a topic, a path or an id) and its
    **per-session keys**, which are literally ``<chat id>:<thread id>`` -- the page draws no
    per-session row, so publishing them was only ever a leak (review, #349). The score and the
    hard count are the session's own, so nothing useful is lost.
    """
    moment = float(now)
    rows = []
    for row in list(live)[-int(limit):]:
        at = _num(getattr(row, "at", 0.0))
        rows.append({"kind": str(getattr(row, "kind", "") or "") or None,
                     "severity": int(_num(getattr(row, "severity", 0))),
                     "age": (max(0.0, moment - at) if at else None)})
    decided_dict = dict(decided or {}) if decided is not None else None
    bots = _drift_bots(alias=alias, decided=decided_dict, recent=rows,
                       snapshots=snapshots, cards=cards)
    return {
        "ready": True,
        "alias": str(alias or "") or None,
        "score": int(_num(decided_dict.get("score"))) if decided_dict else 0,
        "hard": int(_num(decided_dict.get("hard"))) if decided_dict else 0,
        "remind": bool(decided_dict.get("remind")) if decided_dict else False,
        "reset": bool(decided_dict.get("reset")) if decided_dict else False,
        "resets_today": int(_num(decided_dict.get("resets_today"))) if decided_dict else 0,
        "recent": rows,
        "bots": bots,
    }


def state_view(*, backend: str = "", mode: str = "", enabled: Any = None,
               ready: Any = None) -> Dict[str, Any]:
    """``/state``: how the shared state store is set up, and whether it is readable.

    ``ready`` is ``None`` when this bot is not running the store at all -- an absent store is
    not a broken one, and the page says which.
    """
    name = str(backend or "").strip().lower() or "off"
    return {
        "ready": bool(ready) if enabled else None,
        "backend": name,
        "mode": str(mode or "").strip().lower() or None,
        "enabled": bool(enabled),
        "note": ("" if not enabled else ("" if ready else NOT_READY)),
    }


def settings_view(*, cards: Sequence[Mapping[str, Any]] = (),
                  topics: Optional[Sequence[Mapping[str, Any]]] = ()) -> Dict[str, Any]:
    """``/model``, ``/reasoning`` and ``/role``: what each bot runs, and what a topic changes.

    A bot's row is the setting it reports in its own pulse; a topic's row is its binding, which
    wins over the bot's default while that topic's turns run.
    """
    bots = [{"alias": str(card.get("alias") or ""),
             "role": card.get("role"),
             "model": card.get("model"),
             "effort": card.get("effort")}
            for card in cards]
    overrides: List[Dict[str, Any]] = []
    for topic in topics or ():
        for binding in topic.get("bindings") or ():
            overrides.append({
                "topic": topic.get("topic"),
                "agent": binding.get("agent"),
                "role": binding.get("role"),
                "model": binding.get("model"),
                "effort": binding.get("effort"),
            })
    return {"ready": True, "bots": bots,
            # ``None``: the registry was not read, so there is no answer about overrides.
            "topics": (None if topics is None else overrides)}


def controls_view(controls: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The page's controls, picked by name: what a press does, and what it needs (#345).

    Nothing here is an id or a path: an action name, a label, a note, and the values that can
    be picked (a model, an effort level, a bot's alias, a role, a round item's key). A caller
    that collected no controls says so with ``None`` -- an empty list would read as "this bot
    offers nothing", which is a different fact from "nobody read the table".
    """
    if controls is None:
        return None
    if not controls.get("ready"):
        return {"ready": False, "controls": [],
                "text": str(controls.get("text") or NOT_READY)}
    rows: List[Dict[str, Any]] = []
    for raw in controls.get("controls") or ():
        if not isinstance(raw, Mapping):
            continue
        row: Dict[str, Any] = {
            "action": str(raw.get("action") or ""),
            "label": str(raw.get("label") or ""),
            "confirm": bool(raw.get("confirm")),
            "report": bool(raw.get("report")),
            "note": str(raw.get("note") or ""),
            "typed": str(raw.get("typed") or ""),
            "where": str(raw.get("where") or ""),
            # A control that reads or sets *this* bot's own runtime: drawn on this bot's card
            # and nowhere else, because the press lands here (review, #345).
            "self_only": bool(raw.get("self_only")),
            "choices": _picks(raw.get("choices")),
        }
        if raw.get("then"):
            row["then"] = _picks(raw.get("then"))
        if isinstance(raw.get("settings"), Mapping):
            # One form per card (#451): each bot's dropdowns, prefilled with what it runs.
            # Fields and their choices are read by name; nothing else reaches the page.
            row["settings"] = {str(alias): _fields(fields)
                               for alias, fields in raw["settings"].items()}
        if isinstance(raw.get("per_bot"), Mapping):
            # One pick per card (#373): a model or an effort offered for a bot is that bot's
            # own list, as its beat reported it -- never one bot's list shown for another.
            row["per_bot"] = {str(alias): _picks(picks)
                              for alias, picks in raw["per_bot"].items()}
        rows.append(row)
    return {"ready": True, "self": str(controls.get("self") or ""), "controls": rows}


def _picks(raw: Any) -> List[Dict[str, str]]:
    """``[[label, value], …]`` as the page reads it: a pair that is not a pair is dropped."""
    out: List[Dict[str, str]] = []
    for pair in raw or ():
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            out.append({"label": str(pair[0]), "value": str(pair[1])})
    return out


def _fields(raw: Any) -> List[Dict[str, Any]]:
    """One card's settings form, read by name (#451): key, label, current value, choices.

    A field with no key, or with choices that are not pairs, is dropped: the page draws what
    it is given and nothing it has to guess at.
    """
    out: List[Dict[str, Any]] = []
    for field in raw or ():
        if not isinstance(field, Mapping):
            continue
        key = str(field.get("key") or "")
        if not key:
            continue
        out.append({"key": key, "label": str(field.get("label") or key),
                    "value": str(field.get("value") or ""),
                    "choices": _picks(field.get("choices"))})
    return out


def memory_view(*, text: Optional[str] = None) -> Dict[str, Any]:
    """``/memory``: this bot's own lessons, for the admin's eyes only.

    It reaches the wire through its own path, behind the same verified login as a write
    (#342): a bot's notes are its private working memory, not a status field. The file's home
    is never published -- only whether there is anything to read.
    """
    body = str(text or "")
    return {"ready": text is not None, "bytes": len(body.encode("utf-8")), "text": body}


# ------------------------------------------------------------------------------------
# The registry's topics (#332)
# ------------------------------------------------------------------------------------

#: A work item whose phase has not moved for this long reads as stalled. It is the transport's
#: own nudge threshold (``limits.stall_minutes``, thirty minutes by default), so the page and
#: the stall ladder never disagree about when a thing has gone quiet.
STALL_SECONDS = 30 * 60.0

#: The providers whose ``ref`` is safe to publish: a URL or a short ``#12``. A ``local`` ref
#: is a filesystem path and a ``topic`` ref is ``T-<thread>-<n>`` -- a thread id -- so for
#: those two only the link's title goes on the wire.
PUBLIC_PROVIDERS = ("github", "gitlab", "gdrive", "cloud")

#: The phases in which a work item is finished, so no phase change is ever due.
DONE_PHASES = ("done",)


def _iso_seconds(text: Any) -> Optional[float]:
    """An ISO-8601 UTC stamp as epoch seconds, or ``None`` when it is not one."""
    token = str(text or "").strip()
    if not token:
        return None
    try:
        return float(calendar.timegm(time.strptime(token, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


def _since(stamp: Any, moment: float) -> Optional[float]:
    at = _iso_seconds(stamp)
    return None if at is None else max(0.0, moment - at)


#: A topic whose last activity is older than this is collapsed by default on the page --
#: never hidden (#593 slice 1). Thirty days, as the proposal draws it.
STALE_TOPIC_DAYS = 30.0
STALE_TOPIC_SECONDS = STALE_TOPIC_DAYS * 86400.0


def _ref_tokens(value: Any) -> set:
    """The strings an owed row's ``item`` can match for one link: the ref, title, id and the
    trailing number of a URL or ``#N``. Empty for nothing usable."""
    text = str(value or "").strip().lstrip("#").casefold()
    if not text:
        return set()
    found = {text}
    tail = re.search(r"(\d+)$", text)
    if tail:
        found.add(tail.group(1))
    return found


def _link_tokens(raw_link: Any) -> set:
    data = as_dict(raw_link)
    found: set = set()
    for field in ("ref", "name", "title", "id"):
        found |= _ref_tokens(data.get(field))
    return found


def _owed_for_links(raw_links: Sequence[Any], owed: Sequence[Any]) -> int:
    """How many open owed rows name a work item linked in this topic (#596).

    The owed table records an ``item`` (``#592``); a link may carry that as its ref, title or
    id, or as the last segment of a GitHub URL. That is the only shared token, so it is what
    the page expands a stale topic on. A row with no such token stays in the debt table; it
    does not make every topic active.
    """
    if not owed:
        return 0
    tokens: set = set()
    for raw in raw_links:
        tokens |= _link_tokens(raw)
    if not tokens:
        return 0
    count = 0
    for row in owed:
        item = row.get("item") if isinstance(row, Mapping) else getattr(row, "item", None)
        if _ref_tokens(item) & tokens:
            count += 1
    return count


def _project_for(chat_id: Any, thread_id: Any, projects: Optional[Sequence[Mapping[str, Any]]],
                 home_chat_id: Optional[int]) -> Optional[str]:
    """The project key a topic belongs to, or ``None`` for Other / unassigned.

    Bindings are ``(chat_id|None, thread_id)``; ``None`` means the home group. The project
    sequence is already in display order, so a topic bound twice lands once, under the first.
    """
    if not projects or thread_id is None:
        return None
    try:
        thread = int(thread_id)
    except (TypeError, ValueError):
        return None
    chat = None if chat_id is None else int(chat_id)
    for project in projects:
        for pair in project.get("topics") or ():
            try:
                bound_chat, bound_thread = pair
                if int(bound_thread) != thread:
                    continue
            except (TypeError, ValueError):
                continue
            if bound_chat is None:
                if home_chat_id is None or chat == int(home_chat_id):
                    return str(project.get("key") or "") or None
            else:
                try:
                    if chat == int(bound_chat):
                        return str(project.get("key") or "") or None
                except (TypeError, ValueError):
                    continue
    return None


def _public_project(project: Mapping[str, Any]) -> Dict[str, Any]:
    """A project row as the wire may carry it: no binding ids, no checkout path."""
    return {
        "key": str(project.get("key") or ""),
        "repo": str(project.get("repo") or ""),
        "state": str(project.get("state") or ""),
        "enabled": bool(project.get("enabled", True)),
        # 4.4: members are page data (aliases + roles only; never a chat id or a path).
        "members": project_members(project),
        # #827 / #531: monitoring and whether a home topic is set -- never its thread id.
        "monitoring": bool(project.get("monitoring", True)),
        "home_coordination": bool(project.get("home_coordination", False)),
        "clean_names": bool(project.get("clean_names", True)),
        "placement_guard": bool(project.get("placement_guard", True)),
        "home_placement": bool(project.get("home_placement", True)),
        "speaker_icons": bool(project.get("speaker_icons", True)),
        "approval_queue": bool(project.get("approval_queue", True)),
        "home_topic": ("set" if project.get("home_topic") is not None else None),
        "archive_closed_hours": project.get("archive_closed_hours"),
        "archive_inactive_days": project.get("archive_inactive_days"),
        "effort_max": project.get("effort_max") or "",
    }


def _assignee_card(raw: Any) -> Dict[str, Any]:
    """One assignment on a work-card: agent, role, and effort/note only when present."""
    data = as_dict(raw)
    card: Dict[str, Any] = {
        "agent": str(data.get("agent") or "").strip() or None,
        "as": str(data.get("as") or data.get("role") or "").strip() or None,
    }
    effort = str(data.get("effort") or "").strip()
    note = str(data.get("effort_note") or "").strip()
    if effort:
        card["effort"] = effort
    if note:
        card["effort_note"] = note
    return card


def link_cards(links: Sequence[Any] = (), *, now: float,
               stall_seconds: float = STALL_SECONDS) -> List[Dict[str, Any]]:
    """One topic's links, read by name: the ref, its status, its phase, who is on it.

    A work item is **stalled** when its phase has not changed for *stall_seconds* and it is
    neither closed nor done -- the same threshold the transport's nudge ladder uses. A link
    with no ``phase_at`` is not stalled: an unknown age is not a stale one.
    """
    moment = float(now)
    out: List[Dict[str, Any]] = []
    for raw in links:
        data = as_dict(raw)
        provider = str(data.get("provider") or "").strip().lower()
        ref = str(data.get("ref") or "").strip()
        name = str(data.get("title") or "").strip()
        card: Dict[str, Any] = {
            "id": str(data.get("id") or "").strip() or None,
            "role": str(data.get("role") or "").strip() or None,
            "kind": str(data.get("kind") or "").strip() or None,
            # A local link's ref is a path: it stays out of the JSON, and the title speaks.
            "ref": (ref or None) if provider in PUBLIC_PROVIDERS else None,
            "name": name or None,
            # What kind of thing it is (issue, pr, other, none), from the shared filter
            # (#438): the panel's chips filter on this exact value, so it is published once.
            "type": topic_filter.item_type(data),
        }
        if card["role"] == "work":
            stored_phase = str(data.get("phase") or "").strip() or None
            phase = topic_filter.display_phase(data) or None
            status = str(data.get("status") or "").strip() or None
            age = _since(data.get("phase_at"), moment)
            card.update({
                "status": status,
                "phase": phase,
                "stored_phase": stored_phase,
                "phase_age": age,
                "stalled": bool(status != "closed" and stored_phase not in DONE_PHASES
                                and age is not None and age >= float(stall_seconds)),
                "assignees": [_assignee_card(a)
                              for a in data.get("assignees") or ()],
            })
        reviewers = [_assignee_card(a) for a in data.get("reviewers") or ()]
        if reviewers:
            card["reviewers"] = reviewers
        out.append(card)
    return out


def _rotation_due(session: Mapping[str, Any], profile: Mapping[str, Any],
                  drift: Optional[Mapping[str, Any]], age: Optional[float]) -> Optional[str]:
    """Why this session should be handed over, or ``None``: the design's three reasons.

    Drift first, because it is the reason that must not wait; then the profile's own limits
    (``max_turns``, ``max_age_hours``). A limit the profile does not set never trips.
    """
    if drift is not None:
        score = int(_num(drift.get("score")))
        hard = int(_num(drift.get("hard")))
        if score >= DRIFT_RESET_AT or hard >= 2:
            return "drift"
    turns = session.get("turns")
    limit = profile.get("max_turns")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 \
            and isinstance(turns, int) and turns >= limit:
        return "turns"
    limit_age = profile.get("max_age_hours")
    if isinstance(limit_age, (int, float)) and not isinstance(limit_age, bool) \
            and float(limit_age) > 0 and age is not None \
            and age >= float(limit_age) * 3600.0:
        return "age"
    return None


def binding_cards(agents: Mapping[str, Any] = (), *, thread: Any,
                  sessions: Optional[Mapping[Any, Mapping[str, Any]]] = None,
                  profiles: Optional[Mapping[str, Mapping[str, Any]]] = None,
                  drift: Optional[Mapping[Any, Mapping[str, Any]]] = None,
                  now: float) -> List[Dict[str, Any]]:
    """A topic's bindings: the agent, its role, and its session's state.

    The session is written by that agent's own transport, so one may be missing; then the
    turn count is ``null`` (unknown) rather than a zero nobody reported. Nothing here is
    looked up live: availability stays on the bot cards, which read the pulse.
    """
    moment = float(now)
    sessions = sessions or {}
    profiles = profiles or {}
    drift = drift or {}
    out: List[Dict[str, Any]] = []
    for alias in sorted(agents or ()):
        binding = dict(agents[alias] or {})
        key = K.norm(alias)
        session = dict(sessions.get((thread, key)) or {})
        known = bool(session)
        started = _iso_seconds(session.get("started_at"))
        age = None if started is None else max(0.0, moment - started)
        profile = dict(profiles.get(key) or {})
        score = drift.get((thread, key))
        turns = session.get("turns")
        raw_roles = binding.get("roles")
        if not isinstance(raw_roles, (list, tuple)):
            role_one = str(binding.get("role") or "").strip()
            raw_roles = [role_one] if role_one else []
        out.append({
            "agent": str(alias),
            "role": str(binding.get("role") or "").strip() or None,
            "roles": [str(r) for r in raw_roles if str(r).strip()],
            "runtime": str(binding.get("runtime") or "").strip() or None,
            "model": str(binding.get("model") or "").strip() or None,
            "effort": str(binding.get("effort") or "").strip() or None,
            # Turns since the session started -- which is since its last rotation.
            "turns": (int(_num(turns)) if known else None),
            "rotations": (int(_num(session.get("rotations"))) if known else None),
            "session_age": age,
            "handover": (bool(session.get("handover")) if known else None),
            "drift": (None if score is None else int(_num(score.get("score")))),
            "hard": (None if score is None else int(_num(score.get("hard")))),
            "rotation_due": (_rotation_due(session, profile, score, age) if known else None),
        })
    return out


def _topic_id_sets(values: Any) -> Tuple[set, set]:
    """Normalise ``{81}`` / ``{(chat, 81)}`` / ``{"tg-81"}`` into id and pair sets."""
    ids, pairs = set(), set()
    if values is None:
        return ids, pairs
    if isinstance(values, Mapping):
        if "topic_id" in values or "thread_id" in values:
            candidates: Any = [values]
        else:
            candidates = list(values.values())
    elif isinstance(values, (str, bytes)):
        candidates = [values]
    else:
        try:
            candidates = list(values)
        except TypeError:
            candidates = [values]
    for value in candidates:
        if isinstance(value, Mapping):
            try:
                tid = int(value.get("topic_id") or value.get("thread_id"))
            except (TypeError, ValueError):
                continue
            ids.add(tid)
            try:
                chat = int(value.get("chat_id"))
                pairs.add((chat, tid))
            except (TypeError, ValueError):
                pass
        elif isinstance(value, (tuple, list)) and len(value) >= 2:
            try:
                chat, tid = int(value[0]), int(value[1])
            except (TypeError, ValueError):
                continue
            ids.add(tid)
            pairs.add((chat, tid))
        elif isinstance(value, str) and value.strip().lower().startswith("tg-"):
            try:
                ids.add(int(value.strip()[3:]))
            except ValueError:
                continue
        elif isinstance(value, (set, frozenset)):
            more_ids, more_pairs = _topic_id_sets(value)
            ids |= more_ids
            pairs |= more_pairs
        else:
            try:
                ids.add(int(value))
            except (TypeError, ValueError):
                continue
    return ids, pairs


def topic_cards(*, now: float, topics: Sequence[Any] = (),
                sessions: Optional[Mapping[Any, Mapping[str, Any]]] = None,
                profiles: Optional[Mapping[str, Mapping[str, Any]]] = None,
                drift: Optional[Mapping[Any, Mapping[str, Any]]] = None,
                stall_seconds: float = STALL_SECONDS,
                filters: Optional[Any] = None,
                projects: Optional[Sequence[Mapping[str, Any]]] = None,
                home_chat_id: Optional[int] = None,
                owed: Sequence[Any] = (),
                needs_admin: Any = None,
                running: Any = None,
                keep_finished: bool = False) -> List[Dict[str, Any]]:
    """One card per topic the filters keep, most recently active first (#332, #438).

    The default view is the admin's: open topics that still have something to do. A closed
    record is only read when ``state=closed`` (or ``all``) asks for it -- it carries no live
    work -- and then the card says ``closed``.

    The topic's own identity (its thread id, its chat id) is used to reach its session
    records and goes no further: what reaches the wire is the topic's name, its links' refs
    and the agents' aliases.
    """
    moment = float(now)
    chosen = topic_filter.DEFAULT if filters is None else filters
    cards: List[Dict[str, Any]] = []
    for raw in topics:
        data = as_dict(raw)
        status = str(data.get("status") or "open").strip().lower()
        archived = bool(data.get("archived")) or status == "archived"
        if archived and not chosen.show_closed:
            continue
        if not (archived and chosen.show_closed and not chosen.states):
            if status not in chosen.topic_states:
                continue                                # closed topics carry no live work
        thread = data.get("topic_id")
        project_key = _project_for(data.get("chat_id"), thread, projects, home_chat_id)
        project_row = next((row for row in (projects or ())
                            if str(row.get("key") or "") == str(project_key or "")), None)
        roster = None
        if project_row is not None and isinstance(thread, int):
            mapping = parse_topic_members(project_row.get("topic_members"), home_chat_id)
            pair = normalize_topic_pair(data.get("chat_id"), thread, home_chat_id)
            if pair in mapping:
                roster = mapping[pair]
        raw_agents = data.get("agents") or {}
        if roster is not None:
            # #824: the topic's own agent roster counts; roles copied from the project and
            # changed here are marked so a difference is visible on the card.
            agents = {}
            for alias, spec in roster.items():
                entry = dict(raw_agents.get(alias) or {})
                roles = [str(r) for r in (spec or {}).get("roles") or [] if str(r).strip()]
                entry["role"] = roles[0] if roles else ""
                entry["roles"] = roles
                agents[alias] = entry
        else:
            agents = {alias: dict(entry or {}) for alias, entry in raw_agents.items()}
            for entry in agents.values():
                role = str(entry.get("role") or "").strip()
                entry["roles"] = [role] if role else []
        links = link_cards(data.get("links") or (), now=moment, stall_seconds=stall_seconds)
        bindings = binding_cards(agents, thread=thread, sessions=sessions,
                                 profiles=profiles, drift=drift, now=moment)
        proj_members = project_members(project_row) if project_row is not None else {}
        for binding in bindings:
            roles = [str(r) for r in binding.pop("roles", []) if str(r).strip()]
            member = next((spec for name, spec in proj_members.items()
                           if name.lower() == str(binding.get("agent") or "").lower()), None)
            project_roles = [str(r) for r in ((member or {}).get("roles") or [])]
            binding["roles"] = roles
            binding["project_roles"] = project_roles
            binding["role_differs"] = bool(
                project_row is not None and
                sorted(r.lower() for r in roles) != sorted(r.lower() for r in project_roles))
        age = _since(data.get("last_activity"), moment)
        age_days = None if age is None else age / 86400.0
        stale = bool(age is not None and age > STALE_TOPIC_SECONDS)
        owing = _owed_for_links(data.get("links") or (), owed)
        open_assigned = any(
            link.get("role") == "work" and link.get("status") == "open"
            and bool(link.get("assignees")) for link in links)
        active_work = bool(owing or open_assigned)
        admin_ids, admin_pairs = _topic_id_sets(needs_admin)
        running_ids, running_pairs = _topic_id_sets(running)
        try:
            tid_int = int(thread) if thread is not None else None
        except (TypeError, ValueError):
            tid_int = None
        try:
            chat_int = int(data.get("chat_id")) if data.get("chat_id") is not None else None
        except (TypeError, ValueError):
            chat_int = None
        admin_flag = bool(
            (tid_int is not None and tid_int in admin_ids)
            or (chat_int is not None and tid_int is not None
                and (chat_int, tid_int) in admin_pairs))
        running_flag = bool(
            (tid_int is not None and tid_int in running_ids)
            or (chat_int is not None and tid_int is not None
                and (chat_int, tid_int) in running_pairs))
        state_info = topics_btn.derive_state(
            data, owed_rows=owed, admin_needed=admin_flag, running=running_flag,
            now=moment, chat_id=chat_int, thread_id=tid_int,
            home_chat_id=home_chat_id,
            fallback_activity=(moment - float(age) if age is not None else None))
        cards.append({
            "topic": str(data.get("title") or "").strip() or None,
            "status": status,
            "archived": archived,
            "updated": age,
            # #596: the grouping and the stale-topic rule, in one place. A stale topic with
            # owed or open assigned work stays expanded; an unknown age is visible and open.
            "project": project_key,
            "age_days": (round(age_days, 1) if age_days is not None else None),
            "stale": stale,
            "active_work": active_work,
            "owed": owing,
            "collapsed": bool(stale and not active_work),
            "stalled": any(link.get("stalled") for link in links),
            "links": links,
            "bindings": bindings,
            "state": state_info["state"],
            "open_issues": list(state_info["open_issues"]),
        })
    # Most recently active first; a topic that never said goes last, and never becomes a zero.
    cards.sort(key=lambda card: card["updated"] if card["updated"] is not None
               else float("inf"))
    if keep_finished and chosen.default_view:
        return cards
    return list(topic_filter.select_cards(cards, chosen))


def registry_panel(*, now: float, store: Any = None,
                   drift: Optional[Mapping[Any, Mapping[str, Any]]] = None,
                   stall_seconds: float = STALL_SECONDS,
                   filters: Optional[Any] = None,
                   projects: Optional[Sequence[Mapping[str, Any]]] = None,
                   home_chat_id: Optional[int] = None,
                   owed: Sequence[Any] = (),
                   needs_admin: Any = None,
                   running: Any = None) -> Dict[str, Any]:
    """The Topics panel from the store's registry -- the same records ``/topics`` reads.

    A store that is not started, or not yet ``ready``, is reported as such: an empty panel
    would say "no topics" about a registry nobody has read, which is the one thing a status
    page must never do. Nothing here costs a model turn, and no gitbus is read.
    """
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "topics": []}
    topics: List[Dict[str, Any]] = []
    sessions: Dict[Any, Dict[str, Any]] = {}
    for key in store.keys("topic/"):
        place = K.topic_of(key)
        if place is None:
            continue
        thread, alias = place
        data = store.read(key) or {}
        if alias is not None:
            sessions[(thread, K.norm(alias))] = data
            continue
        try:
            topics.append(Topic.from_dict(data).to_dict())
        except RecordError:
            # A record this bot cannot read is left out and logged: a page that raises is
            # worse than one that is thin.
            logger.warning("web dashboard: topic/%s is unreadable; leaving it off the page",
                           thread)
    profiles: Dict[str, Dict[str, Any]] = {}
    for key in store.keys("agent/"):
        parts = key.split("/")
        if len(parts) == 3 and parts[2] == "profile":
            try:
                profiles[K.norm(parts[1])] = Profile.from_dict(store.read(key) or {}).to_dict()
            except RecordError:
                logger.warning("web dashboard: %s is unreadable; no limits from it", key)
    chosen = topic_filter.DEFAULT if filters is None else filters
    cards = topic_cards(now=now, topics=topics, sessions=sessions, profiles=profiles,
                        drift=drift, stall_seconds=stall_seconds, filters=chosen,
                        projects=projects, home_chat_id=home_chat_id, owed=owed,
                        needs_admin=needs_admin, running=running)

    def _topic_hidden(raw: Any) -> bool:
        data = as_dict(raw)
        status = str(data.get("status") or "open").strip().lower()
        archived = bool(data.get("archived")) or status == "archived"
        if archived and not chosen.show_closed:
            return False
        if not (archived and chosen.show_closed and not chosen.states):
            if status not in chosen.topic_states:
                return False
        links = list(data.get("links") or ())
        return not (chosen.topic_ok(status, links, archived=archived) and chosen.search_ok(data))

    panel: Dict[str, Any] = {"ready": True,
                             "topics": cards,
                             # What the filters did, so the panel can say "3 hidden" rather
                             # than look empty (#438). Counted the way `/topics` counts it: a
                             # record the *filters* left out, not every closed/archived record
                             # the view never asked for (#438 review, #597).
                             "hidden": sum(1 for raw in topics if _topic_hidden(raw)),
                             "filters": filters_view(chosen)}
    if projects is not None:
        # #596: projects first, their topics inside; anything unmatched lands in Other /
        # unassigned once. A project with no visible topic keeps its section (and its count
        # says zero) -- an empty section is information, an absent project is not.
        # #1022: the project view is the same open-topic list as the Telegram Topics button
        # (finished topics included, archived still hidden), with the same short states.
        group_cards = cards
        if chosen.default_view:
            group_cards = topic_cards(
                now=now, topics=topics, sessions=sessions, profiles=profiles,
                drift=drift, stall_seconds=stall_seconds, filters=chosen,
                projects=projects, home_chat_id=home_chat_id, owed=owed,
                needs_admin=needs_admin, running=running, keep_finished=True)
        groups: List[Dict[str, Any]] = []
        by_key: Dict[str, Dict[str, Any]] = {}
        for project in projects:
            group = _public_project(project)
            group.update({"topics": [], "count": 0, "stale": 0})
            groups.append(group)
            by_key[group["key"]] = group
        unassigned: List[Dict[str, Any]] = []
        for card in group_cards:
            group = by_key.get(str(card.get("project") or ""))
            (group["topics"] if group is not None else unassigned).append(card)
        for group in groups:
            # #1022: the project view has the Topics button's order: needs-you first,
            # then most recently active (the stable sort keeps the existing recency order).
            group["topics"].sort(
                key=lambda card: 0 if card.get("state") == topics_btn.NEEDS_YOU else 1)
            group["count"] = len(group["topics"])
            group["stale"] = sum(1 for card in group["topics"] if card.get("stale"))
        unassigned.sort(
            key=lambda card: 0 if card.get("state") == topics_btn.NEEDS_YOU else 1)
        panel["projects"] = groups
        panel["unassigned"] = unassigned
    return panel


def problems_view(problems: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The read-only problems panel (#1160): named fields only, never raw log text.

    The transport's problems module builds a sanitized summary; this picks the fields the
    page draws by name so a changed record can never widen what reaches the wire.
    """
    if problems is None:
        return None
    if not problems.get("ready"):
        return {"ready": False, "projects": [], "general": None,
                "text": str(problems.get("text") or NOT_READY)}

    def project_row(raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, Mapping):
            return None
        kinds = []
        for kind in raw.get("kinds") or ():
            if not isinstance(kind, Mapping):
                continue
            causes = []
            for item in kind.get("causes") or ():
                if not isinstance(item, Mapping):
                    continue
                causes.append({
                    "cause": str(item.get("cause") or "other"),
                    "count": int(_num(item.get("count"))),
                    "age_seconds": (max(0.0, _num(item.get("age_seconds")))
                                    if item.get("age_seconds") is not None else None),
                    "example": str(item.get("example") or ""),
                })
            row = {
                "kind": str(kind.get("kind") or ""),
                "label": str(kind.get("label") or ""),
                "total": int(_num(kind.get("total"))),
                "causes": causes,
            }
            if kind.get("more"):
                row["more"] = int(_num(kind.get("more")))
            kinds.append(row)
        return {
            "project": str(raw.get("project") or ""),
            "total": int(_num(raw.get("total"))),
            "kinds": kinds,
        }

    rows = [row for row in (project_row(item) for item in problems.get("projects") or ())
            if row is not None]
    general = project_row(problems.get("general"))
    return {
        "ready": True,
        "window_hours": 24,
        "generated_at": (float(_num(problems.get("generated_at")))
                         if problems.get("generated_at") is not None else None),
        "projects": rows,
        "general": general,
    }


def schedules_view(schedules: Optional[Sequence[Any]] = None) -> Optional[List[Dict[str, Any]]]:
    """The read-only schedule list for the page; never the creator identity (#990)."""
    if schedules is None:
        return None
    rows: List[Dict[str, Any]] = []
    for raw in schedules:
        data = as_dict(raw)
        rows.append({
            "id": str(data.get("id") or ""),
            "action": str(data.get("action") or ""),
            "target": str(data.get("target") or ""),
            "fire_at": data.get("fire_at"),
            "at": data.get("at"),
            "until": data.get("until"),
            "max_runs": data.get("max_runs"),
            "on_miss": str(data.get("on_miss") or ""),
            "last_run": data.get("last_run"),
            "last_status": data.get("last_status"),
            "runs": int(data.get("runs") or 0),
        })
    return rows


def filters_view(filters: Any = None) -> Dict[str, Any]:
    """The filters as the page reads them: what is selected, what it may select (#438).

    The choices come from :mod:`swarmly.telegram.topic_filter`, the one place that knows them,
    so the page cannot offer a filter the transport does not understand.
    """
    chosen = topic_filter.DEFAULT if filters is None else filters
    return {
        "selected": chosen.as_query(),
        "words": chosen.describe(),
        "asked": chosen.asked,
        # The default view is "showing: open" whatever the URL says (#512): the panel marks
        # the open chip with this, so the first screen says what it left out instead of
        # looking like an unfiltered list.
        "default": not chosen.asked,
        "unknown": list(chosen.unknown),
        "choices": {"type": list(topic_filter.TYPES), "state": list(topic_filter.STATES),
                    "stage": list(topic_filter.STAGES)},
    }


def _enrich_drift(drift: Dict[str, Any], *, snapshots: Sequence[Snapshot] = (),
                  cards: Sequence[Mapping[str, Any]] = (),
                  now: float = 0.0) -> Dict[str, Any]:
    if not drift.get("ready"):
        return drift
    alias = str(drift.get("alias") or "")
    drift["bots"] = _drift_bots(alias=alias, decided=drift, recent=drift.get("recent") or (),
                                snapshots=snapshots, cards=cards)
    return drift


def _valid_quarantine_id(value: Any) -> bool:
    """A Telegram id: an int or non-empty str, never a list/dict/bool (#570 blocker)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return bool(value.strip())
    return False


def verify_quarantine_record(
    alias: Any, record: Any, *,
    desk_id: Any = None,
    desk_alias: str = "",
    inbound_evidence: Optional[Mapping[Any, Mapping[str, Any]]] = None,
    allow_peer_inbound: bool = False,
) -> bool:
    """Verify a shared ``quarantine/<alias>`` record (#570, #951)."""
    if not isinstance(record, Mapping):
        return False
    target_id = record.get("target_id")
    sender_id = record.get("sender_id")
    evidence = record.get("evidence")
    writer = str(record.get("_writer") or "").strip().lower()
    alias_l = str(alias or "").strip().lower()
    if not alias_l:
        return False
    if target_id is not None and not _valid_quarantine_id(target_id):
        return False
    if desk_id is not None and (
            (target_id is not None and str(target_id) == str(desk_id))
            or (sender_id is not None and str(sender_id) == str(desk_id))
            or (desk_alias and alias_l == desk_alias)):
        return False
    elif desk_alias and alias_l == desk_alias:
        return False
    seen_by = str(record.get("seen_by") or "").strip().lower()
    if record.get("self") or seen_by == alias_l:
        return bool(writer) and writer == alias_l
    if not (_valid_quarantine_id(record.get("chat_id"))
            and _valid_quarantine_id(record.get("message_id"))):
        return False
    if not _valid_quarantine_id(sender_id):
        return False
    if (not isinstance(evidence, (list, tuple)) or not evidence
            or not all(isinstance(item, str) for item in evidence)):
        return False
    if inbound_evidence is not None:
        own = inbound_evidence.get((record.get("chat_id"), record.get("message_id")))
        if not own:
            return False
        own_sender, own_evidence = own.get("sender_id"), own.get("evidence")
        if not _valid_quarantine_id(own_sender):
            return False
        if str(own_sender) != str(sender_id):
            return False
        if str(own.get("sender") or "").lower() != alias_l:
            return False
        if desk_id is not None and str(own_sender) == str(desk_id):
            return False
        if (not isinstance(own_evidence, (list, tuple))
                or not all(isinstance(item, str) for item in own_evidence)):
            return False
        return bool(set(evidence) & set(own_evidence))
    if allow_peer_inbound:
        # Desk has no _inbound_evidence: require an authenticated non-target peer writer.
        return bool(writer) and writer != alias_l and (not seen_by or writer == seen_by)
    return False


def clean_quarantine_record(value: Mapping[str, Any], writer: Any) -> Dict[str, Any]:
    """Strip internal _-prefixed keys from a stored record and attach the trusted _writer."""
    clean = {k: v for k, v in value.items() if not str(k).startswith("_")}
    clean["_writer"] = str(writer or "").strip().lower()
    return clean


def quarantine_vouch_digest(
    alias: Any,
    event: Any,
    chat_id: Any,
    message_id: Any,
    sender_id: Any,
    evidence: Any,
    reason: Any = "honeytoken",
) -> str:
    """Canonical SHA-256 digest binding a quarantine vouch to all displayed/checked fields (#958)."""
    payload = json.dumps({
        "alias": str(alias or "").strip().lower(),
        "event": str(event or "").strip(),
        "chat_id": str(chat_id),
        "message_id": str(message_id),
        "sender_id": str(sender_id),
        "evidence": sorted({str(item) for item in (evidence or ()) if isinstance(item, str)}),
        "reason": str(reason or "honeytoken").strip(),
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def fold_quarantine_view(
    shared: Optional[Mapping[str, Any]], *,
    sticky: Optional[Mapping[str, Any]] = None,
    local: Optional[Mapping[str, Any]] = None,
    released_fn: Optional[Any] = None,
    verify_fn: Optional[Any] = None,
    host_group_fn: Optional[Any] = None,
    desk_alias: str = "",
    remember_fn: Optional[Any] = None,
) -> Dict[str, Dict[str, Any]]:
    """Pure quarantine fold shared by the transport and the desk (#951). Never raises."""
    records: Dict[str, Dict[str, Any]] = {}
    for alias, record in (shared or {}).items():
        if not isinstance(record, Mapping):
            continue
        try:
            if callable(released_fn) and released_fn(record, alias):
                continue
            if callable(remember_fn):
                remember_fn(alias, record)
            key = str(alias).lower()
            if sticky is not None:
                kept = sticky.get(key)
                if kept is not None and not (callable(released_fn) and released_fn(kept, alias)):
                    records[key] = dict(kept)
            elif callable(verify_fn) and verify_fn(alias, record):
                records[key] = dict(record)
        except Exception:                              # noqa: BLE001 - skip malformed record
            continue
    for alias, record in (sticky or {}).items():
        if not isinstance(record, Mapping):
            continue
        try:
            if not (callable(released_fn) and released_fn(record, alias)):
                records.setdefault(str(alias).lower(), dict(record))
        except Exception:                              # noqa: BLE001
            continue
    for alias, record in (local or {}).items():
        if not isinstance(record, Mapping):
            continue
        try:
            if not (callable(released_fn) and released_fn(record, alias)):
                records[str(alias).lower()] = dict(record)
        except Exception:                              # noqa: BLE001
            continue
    if callable(host_group_fn):
        for alias, record in list(records.items()):
            try:
                for member in host_group_fn(alias):
                    if member and member != desk_alias:
                        records.setdefault(member, record)
            except Exception:                          # noqa: BLE001
                continue
    return records


def _telegram_message_link(home_chat_id: Any, inbox_topic_id: Any, message_id: Any) -> str:
    """Build ``https://t.me/c/<group>/<inbox>/<message_id>`` from trusted ids only (I4)."""
    try:
        cid = int(home_chat_id or 0)
        tid = int(inbox_topic_id or 0)
        mid = int(message_id or 0)
    except (TypeError, ValueError):
        return ""
    if not cid or tid <= 0 or mid <= 0:
        return ""
    raw = str(cid)
    slug = raw[4:] if raw.startswith("-100") else str(abs(cid))
    if not slug.isdigit():
        return ""
    return f"https://t.me/c/{slug}/{tid}/{mid}"


def inbox_view(
    *, now: float,
    snapshots: Sequence[Snapshot] = (),
    quarantine: Optional[Mapping[str, Mapping[str, Any]]] = None,
    owed: Sequence[Any] = (),
    home_chat_id: Any = None,
    inbox_topic_id: Any = None,
) -> Dict[str, Any]:
    """Read-only Admin inbox view for ``/state.json`` (#951, §2, I4/I5/T5-T7)."""
    import hashlib
    from swarmly.github.monitor_text import safe_title
    cards: List[Dict[str, Any]] = []
    bot_statuses: Dict[str, Any] = {}
    bot_hidden: Dict[str, int] = {}
    for snap in snapshots:
        alias = str(getattr(snap, "alias", "") or "").strip()
        if not alias:
            continue
        pending = getattr(snap, "pending_approvals", None)
        is_stale = bool(snap.is_stale(now)) if hasattr(snap, "is_stale") else False
        snap_state = str(getattr(snap, "state", "") or "").strip().lower()
        if is_stale or snap_state == "down":
            poster_status = "poster offline"
        elif snap_state in ("frozen", "paused"):
            poster_status = f"poster {snap_state}"
        else:
            poster_status = ""
        if pending is None or is_stale:
            bot_statuses[alias] = "unknown"
            continue
        raw_total = getattr(snap, "pending_approvals_total", None)
        total = (max(int(raw_total), len(pending))
                 if isinstance(raw_total, int) and not isinstance(raw_total, bool)
                 and raw_total >= 0 else len(pending))
        bot_statuses[alias] = total
        if total > len(pending):
            bot_hidden[alias] = total - len(pending)
        for row in pending:
            if not isinstance(row, Mapping):
                continue
            mid = row.get("message_id")
            link = _telegram_message_link(home_chat_id, inbox_topic_id, mid)
            cards.append({
                "bot": alias,  # I5: attributed to snapshot's own alias, never self-declared
                "poster_status": poster_status,
                "card_token": str(row.get("card_token") or ""),
                "kind": str(row.get("kind") or ""),
                "binding": safe_title(str(row.get("binding") or "")),
                "short_head": str(row.get("short_head") or ""),
                "status": str(row.get("status") or "open"),
                "posted_at": _num(row.get("posted_at")),
                "message_id": (int(mid) if isinstance(mid, int) and not isinstance(mid, bool)
                               else None),
                "summary": safe_title(str(row.get("summary") or "")),
                "link": link,
            })
    cards.sort(key=lambda c: (-float(c.get("posted_at") or 0.0), c["bot"], c["card_token"]))

    by_event: Dict[str, Dict[str, Any]] = {}
    for alias, rec in (quarantine or {}).items():
        if not isinstance(rec, Mapping):
            continue
        ev = str(rec.get("event") or alias).strip()
        bucket = by_event.setdefault(ev, {
            "aliases": set(),
            "since": _num(rec.get("since")),
            "event_token": hashlib.sha256(ev.encode("utf-8")).hexdigest()[:12],
            "reason": safe_title(str(rec.get("reason") or "honeytoken")),
            "reporters": set(),
        })
        bucket["aliases"].add(str(alias).strip().lower())
        writer = str(rec.get("_writer") or "").strip().lower()
        if writer:
            bucket["reporters"].add(writer)
        for v in (rec.get("_vouchers") or ()):
            name = str(v or "").strip().lower()
            if name:
                bucket["reporters"].add(name)
        if _num(rec.get("since")) and (not bucket["since"] or _num(rec.get("since")) < bucket["since"]):
            bucket["since"] = _num(rec.get("since"))
    quarantined = [
        {
            "aliases": sorted(v["aliases"]),
            "since": v["since"],
            "event_token": v["event_token"],
            "reason": v["reason"],
            "reporters": sorted(v["reporters"]),
        }
        for v in sorted(by_event.values(), key=lambda x: (x["since"], x["event_token"]))
    ]

    admin_owed = [
        row for row in owed_rows(owed, now=now)
        if str(row.get("debtor") or "").strip().lower() == "admin"
    ]
    return {
        "cards": cards,
        "bot_statuses": bot_statuses,
        "bot_hidden": bot_hidden,
        "hidden": sum(bot_hidden.values()),
        "quarantined": quarantined,
        "admin_owed": admin_owed,
    }


def watch_state(*, now: float, snapshots: Sequence[Snapshot] = (),
                usage: Optional[Mapping[str, Mapping[str, Any]]] = None,
                roles: Optional[Mapping[str, str]] = None, coordinator: str = "",
                lease: Optional[Any] = None, round_state: Optional[Any] = None,
                owed: Sequence[Any] = (), registry: Optional[Mapping[str, Any]] = None,
                peers: Sequence[Any] = (), drift: Optional[Mapping[str, Any]] = None,
                store: Optional[Mapping[str, Any]] = None,
                controls: Optional[Mapping[str, Any]] = None,
                desk: Optional[Mapping[str, Any]] = None,
                projects: Optional[Sequence[Mapping[str, Any]]] = None,
                inbox: Optional[Mapping[str, Any]] = None,
                schedules: Optional[Sequence[Any]] = None,
                problems: Optional[Mapping[str, Any]] = None
                ) -> Dict[str, Any]:
    """The JSON the page polls: the same records the pinned card is built from, in full.

    The card drops detail to fit 4,096 characters; a page has room, so nothing is cut here --
    but nothing is looked up either: this is a view over records the transport already took.
    """
    moment = float(now)
    cards = bot_cards(now=moment, snapshots=snapshots, usage=usage, roles=roles)
    # The lease is the authority (#83): a name the caller remembers can be stale, the folded
    # lease record cannot be older than the term it carries.
    holder = (str(getattr(lease, "holder", "") or "").strip()
              or str(coordinator or "").strip() or None)
    expires = _num(getattr(lease, "expires_at", 0.0))
    items = _round_items(round_state)
    done = sum(1 for item in items if item["state"] in ("merged", "closed", "done"))
    return {
        "at": moment,
        "refreshed": time.strftime("%H:%M:%SZ", time.gmtime(moment)),
        "coordinator": holder,
        "lease": {
            "holder": holder,
            "term": int(_num(getattr(lease, "term", 0))) or None,
            "expires_in": (max(0.0, expires - moment) if expires else None),
            "status": str(getattr(lease, "status", "") or "") or None,
        },
        "round": ({"name": str(getattr(round_state, "round", "") or "") or None,
                   "status": str(getattr(round_state, "status", "") or "") or None,
                   "done": done, "total": len(items),
                   "items": items}
                  if round_state is not None else None),
        "bots": cards,
        "total": swarm_total(cards),
        "owed": owed_rows(owed, now=moment),
        # A caller that did not collect the registry says so with ``None``: the page hides the
        # panel rather than claiming a registry nobody read.
        "registry": (None if registry is None else
                     {"ready": bool(registry.get("ready")),
                      "topics": list(registry.get("topics") or ()),
                      # #438: what the filters left out, and which ones the page drew with.
                      "hidden": int(registry.get("hidden") or 0),
                      "filters": dict(registry.get("filters") or filters_view()),
                      # #596: projects first, when the caller collected them. A worker or the
                      # desk always passes the list (empty is a real "no projects"), so the
                      # page can draw Other / unassigned; a caller that did not collect them
                      # gets no key and the page keeps the flat list.
                      **({"projects": list(registry.get("projects") or ()),
                          "unassigned": list(registry.get("unassigned") or ())}
                         if "projects" in registry else {})}),
        # #596: the effective project records, without their binding ids (the page groups by
        # the registry's own groups; this is the API's read-only project list).
        "projects": (None if projects is None
                     else [_public_project(project) for project in projects]),
        # The read commands' own views (#344). Each is ``None`` when the caller did not collect
        # it -- a view nobody read is not an empty one.
        "roster": roster_view(cards=cards, peers=peers or (), coordinator=holder),
        "drift": (None if drift is None else _enrich_drift(dict(drift), snapshots=snapshots, cards=cards, now=moment)),
        "store": (None if store is None else dict(store)),
        # The desk's health (#581): ``None`` when this bot does not know of a desk. The page
        # draws its "Desk is down: read-only view from …" banner from ``up``/``served_by``.
        "desk": (None if desk is None else dict(desk)),
        # The controls the page may press (#345). ``None`` when the caller did not collect
        # them, exactly like the views above: a page nobody wired must not draw buttons.
        "controls": controls_view(controls),
        # A registry nobody collected is ``None`` here too: an empty ``topics`` would read as
        # "no topic overrides" instead of "not read" (review, #349).
        "settings": (None if not cards else
                     settings_view(cards=cards,
                                   topics=(None if registry is None
                                           else (registry.get("topics") or ())))),
        "inbox": (dict(inbox) if inbox is not None else None),
        "schedules": schedules_view(schedules),
        # #1160: the project problem summary, a read-only view behind the same admin login.
        "problems": problems_view(problems),
    }


def desk_state(*, now: float, snapshots: Sequence[Snapshot] = (),
               usage: Optional[Mapping[str, Mapping[str, Any]]] = None,
               roles: Optional[Mapping[str, str]] = None, lease: Optional[Any] = None,
               owed: Sequence[Any] = (), registry: Optional[Mapping[str, Any]] = None,
               store: Optional[Mapping[str, Any]] = None,
               controls: Optional[Mapping[str, Any]] = None,
               projects: Optional[Sequence[Mapping[str, Any]]] = None,
               inbox: Optional[Mapping[str, Any]] = None,
               schedules: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """The desk's page JSON (2.4): the same board, with no round or drift.

    Every input comes from the desk's read-only view (2.3): the peers' pulse snapshots, the
    store's lease/owed/registry. Since 3.1 the desk may carry the admin's presses as its own
    CONTROL notes (``controls`` from :mod:`swarmly.telegram.desk.actions`); a desk that wires
    none keeps ``POST`` a 405 exactly as before.
    """
    return watch_state(now=now, snapshots=snapshots, usage=usage, roles=roles,
                       coordinator=str(getattr(lease, "holder", "") or ""),
                       lease=lease, owed=owed, registry=registry, store=store,
                       controls=controls, projects=projects, inbox=inbox,
                       schedules=schedules)


def _round_items(round_state: Optional[Any]) -> List[Dict[str, Any]]:
    """The round's items, by name: the checklist progress is all the strip needs (#240)."""
    items = getattr(round_state, "items", None)
    if not isinstance(items, dict):
        return []
    out: List[Dict[str, Any]] = []
    for key, raw in items.items():
        if not isinstance(raw, dict):
            continue
        out.append({
            "item": str(key),
            "state": str(raw.get("state") or "").strip().lower(),
            "owner": str(raw.get("owner") or "") or None,
            "pr": raw.get("pr") if isinstance(raw.get("pr"), int) else None,
        })
    return out


# ------------------------------------------------------------------------------------
# Who may read it (slice 2: the Telegram Mini App)
# ------------------------------------------------------------------------------------


def allowed_hosts(*, public_host: str = "") -> List[str]:
    """The ``Host`` values the server answers for: the loopback, plus the configured one.

    Binding the loopback is not enough on its own: a page served from a name that *resolves*
    to ``127.0.0.1`` is same-origin with this one, so its script could read ``/state.json``.
    Refusing every ``Host`` but these is what stops it (review, #256 — DNS rebinding).
    """
    hosts = list(LOOPBACK_HOSTS)
    public = str(public_host or "").strip().lower()
    if public:
        hosts.append(public)
        public_host_only = public.split(":", 1)[0]
        hosts.append(public_host_only)
    return hosts


def verify_init_data(raw: str, *, bot_token: str, admin_id: Any = 0,
                     now: Optional[float] = None, max_age: float = INIT_MAX_AGE
                     ) -> tuple[bool, str]:
    """``(ok, why not)`` for a Telegram Mini App's ``initData`` string.

    The check is Telegram's own (Web App docs): the payload is ``key=value`` pairs, and the
    ``hash`` field is ``HMAC-SHA256`` of the rest -- sorted, newline-joined -- under a secret
    that is itself ``HMAC-SHA256`` of the bot token keyed by ``"WebAppData"``. On top of that
    this refuses a signature older than *max_age* (a replayed one), one dated in the future,
    and any user that is not the ``admin_user_id``: the page is the admin's, so a member who
    somehow holds a valid payload still reads nothing.
    """
    moment = time.time() if now is None else float(now)
    text = str(raw or "").strip()
    if not text:
        return False, "no init data"
    if not bot_token:
        return False, "no bot token to check it against"
    pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=False)
    fields = dict(pairs)
    given = fields.pop("hash", "")
    if not given:
        return False, "no hash in the payload"
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        return False, "the hash does not match the payload"
    try:
        signed_at = float(fields.get("auth_date") or "")
    except (TypeError, ValueError):
        return False, "no auth_date"
    if max_age > 0 and moment - signed_at > max_age:
        return False, "the payload is older than %ds" % int(max_age)
    if signed_at - moment > 60:
        return False, "the payload is dated in the future"
    try:
        user = json.loads(fields.get("user") or "{}")
    except ValueError:
        return False, "the user field is unreadable"
    wanted = int(admin_id or 0)
    if not wanted:
        return False, "no admin_user_id to check against"
    if int(user.get("id") or 0) != wanted:
        return False, "not the admin"
    return True, "ok"


# ------------------------------------------------------------------------------------
# The page
# ------------------------------------------------------------------------------------


def page_html(*, title: str = "Swarm", every: float = 3.0) -> str:
    """The markup: it links the stylesheet and script served beside it (#576), and pulls
    nothing from another origin."""
    return (_PAGE
            .replace("__TITLE__", _escape(title))
            .replace("__EVERY_MS__", str(int(max(1.0, float(every)) * 1000)))
            .replace("__STATE_PATH__", STATE_PATH)
            .replace("__MEMORY_PATH__", MEMORY_PATH)
            .replace("__ACTION_PATH__", ACTION_PATH))


def _escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


_WEB_DIR = Path(__file__).with_name("web")
#: The page is markup only: it links the two files below, so the desk can serve the same
#: three from disk and the script is not rebuilt on every request (#576).
_PAGE = (_WEB_DIR / "index.html").read_text(encoding="utf-8")
APP_JS = (_WEB_DIR / "app.js").read_text(encoding="utf-8")
STYLE_CSS = (_WEB_DIR / "style.css").read_text(encoding="utf-8")


# ------------------------------------------------------------------------------------
# The server
# ------------------------------------------------------------------------------------


def action_answer(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """A write's answer, read by name: what ran, how it went, the words, the confirm code.

    Nothing else reaches the wire. The *text* is the policy's own answer -- the same words the
    Telegram button gives -- so a page shows exactly what a presser would have read, and no
    field here is ever an id or a path.
    """
    ok = bool(raw.get("ok"))
    out: Dict[str, Any] = {
        "ok": ok,
        "verdict": str(raw.get("verdict") or ("ok" if ok else "refused"))[:24],
        "text": str(raw.get("text") or "")[:2000],
    }
    for name in ("refused", "action", "target", "confirm"):
        value = str(raw.get(name) or "").strip()
        if value:
            out[name] = value[:64]
    return out


def _takes_filters(provider: Any) -> bool:
    """Whether *provider* accepts a ``filters`` keyword -- the page's topic filters (#438)."""
    try:
        params = inspect.signature(provider).parameters
    except (TypeError, ValueError):                 # a builtin or a C callable: no signature
        return False
    if "filters" in params:
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


class _ExclusiveHTTPServer(ThreadingHTTPServer):
    """A dashboard port that only one process on the host can hold (#510).

    ``ThreadingHTTPServer`` ships ``allow_reuse_address = True``, which sets ``SO_REUSEADDR``.
    On Windows that does not mean what it means on POSIX: a *second* process may bind a port
    that is already listening, and the OS then hands each connection to whichever socket it
    picks. Four transports on one host all bound ``127.0.0.1:8787`` and requests reached a
    non-holder's lease pointer instead of the holder's page.

    So: on Windows, "exclusive" is said outright -- ``SO_EXCLUSIVEADDRUSE``, which refuses a
    bind over any other socket on the port -- and ``SO_REUSEADDR`` is never set. On POSIX
    ``SO_REUSEADDR`` is kept, because there it only shortens the wait for a ``TIME_WAIT``
    socket, never admits a second live listener; dropping it would make a restart fail for up
    to a minute with no gain. A bind on a port someone else holds raises ``OSError`` in both
    cases, and the caller's retry path handles it.
    """

    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def server_bind(self) -> None:
        option = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if option is not None:
            # Must be set before bind(): after it, Windows answers WSAEINVAL.
            self.socket.setsockopt(socket.SOL_SOCKET, option, 1)
        super().server_bind()


class DashboardServer:
    """A read-only HTTP server for the page, on the loopback, for as long as it is started.

    ``provider`` is called once per request and returns the JSON-able state; anything it
    raises is a 503 with a JSON body, never a traceback on the wire. The server owns one
    daemon thread, so a stuck request cannot hold the transport's shutdown.

    ``action`` is the one write path (#342). It is a plain callable -- the transport hands the
    request to its own dispatch -- so this module stays free of asyncio, and a server without
    one is read-only exactly as before.

    ``authorize`` is the desk's loopback token (§9, 2.5): ``(peer, host, origin,
    authorization, write) -> (principal, why not)``. With one wired, the loopback page is the
    admin's and a request without the token is a 403; a public name still needs the Mini App's
    ``initData``. ``None`` keeps the plain dashboard exactly as it was.
    """

    def __init__(self, provider: Callable[[], Mapping[str, Any]], *, port: int = 0,
                 host: str = HOST, title: str = "Swarm", every: float = 3.0,
                 public_host: str = "", bot_token: str = "", admin_id: Any = 0,
                 init_max_age: float = INIT_MAX_AGE,
                 read_max_age: float = READ_MAX_AGE,
                 action: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
                 memory: Optional[Callable[[], Optional[str]]] = None,
                 authorize: Optional[Callable[..., Tuple[Optional[Any], str]]] = None
                 ) -> None:
        self.provider = provider
        #: Whether the provider takes this request's topic filters (#438). A provider that
        #: does is called with them; one that does not (a test's ``lambda: {...}``) is called
        #: as it is, so adding filters never broke a page that has none.
        self.filters_ok = _takes_filters(provider)
        self.host = host
        self.requested_port = int(port)
        self.title = title
        self.every = every
        #: The write path (#342): ``{action, target, value, code}`` in, ``{ok, text, …}`` out.
        #: ``None`` means no controls are wired, and a POST stays a 405.
        self.action = action
        #: The name the page is reached under behind a tunnel (#240 slice 2). Empty means the
        #: server only answers for the loopback, and every request is local.
        self.public_host = str(public_host or "").strip().lower()
        #: The Mini App's ``initData`` is checked against these. Empty token or admin means
        #: "no public host", which never asks for one -- and, since #342, no write either.
        self.bot_token = str(bot_token or "")
        self.admin_id = admin_id
        self.init_max_age = float(init_max_age)
        #: Reads get a longer window than writes (#445): the page polls with the one payload
        #: Telegram stamped when it opened, and never gets a new one.
        self.read_max_age = float(read_max_age)
        #: ``/memory``'s text (#344), served only to a verified admin login. ``None`` means this
        #: page has no memory to show, and that path stays a 404.
        self.memory = memory
        #: The loopback page's own door (§9, 2.5): the desk's ``authorize_local``, which reads
        #: ``<state_dir>/dashboard.token`` on each call (so a rotation applies without a
        #: restart). ``None`` means no local token is wired and the loopback is open, as on a
        #: transport's own dashboard.
        self.authorize = authorize
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # -- reading it ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        """Whether the server is up. The thread's own liveness counts: a serve thread that
        died would otherwise be reported as "serving" forever (review, #256)."""
        return bool(self._httpd is not None and self._thread is not None
                    and self._thread.is_alive())

    @property
    def requires_init(self) -> bool:
        """A page reachable under a public name is the admin's alone: it asks for ``initData``."""
        return bool(self.public_host)

    def needs_init(self, host: str) -> bool:
        """Whether a request from *host* must carry ``initData``.

        A loopback request never does: the operator on the host itself is not a stranger, and
        turning the Mini App on must not take away the plain local page (review, #258). The
        ``Host`` check still applies to it, so this is not a hole in the rebinding rule.
        """
        if not self.requires_init:
            return False
        name = str(host or "").strip().lower()
        name = name.rsplit(":", 1)[0] if name.count(":") == 1 else name
        return name not in LOOPBACK_HOSTS

    @property
    def hosts(self) -> List[str]:
        return allowed_hosts(public_host=self.public_host)

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1]) if self._httpd is not None else 0

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}{PAGE_PATH}"

    def state(self, *, filters: Any = None) -> Dict[str, Any]:
        """The provider's answer, as a plain dict: what the JSON endpoint serves.

        *filters* is the request's own topic filter (#438), passed through when the provider
        takes one; a provider that does not is called as it is, so a page without filters is
        answered exactly as before.
        """
        if filters is not None and self.filters_ok:
            return dict(self.provider(filters=filters) or {})
        return dict(self.provider() or {})

    # -- running it ------------------------------------------------------------------
    def start(self) -> str:
        """Bind the port and serve in a background thread. Returns the page's URL."""
        if self._httpd is not None:
            return self.url
        httpd = _ExclusiveHTTPServer((self.host, self.requested_port), self._handler())
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="swarm-web-dashboard",
                                        daemon=True)
        self._thread.start()
        return self.url

    def stop(self, *, timeout: float = 0.5) -> None:
        """Close the port. Bounded, because this can run on the event loop (#256 review).

        ``shutdown()`` waits for the serve loop to notice, and the join waits for the thread;
        both are capped so a failover or a shutdown cannot stall the transport behind a
        request that is mid-flight. A thread that outlives the timeout is a daemon and dies
        with the process.
        """
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        try:
            httpd.shutdown()
        finally:
            httpd.server_close()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))

    def __enter__(self) -> "DashboardServer":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- the protocol ----------------------------------------------------------------
    def _handler(self) -> type:
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "swarmly-dashboard"
            sys_version = ""
            # A stalled client must not hold its thread for good: the body a refusal drains is
            # read from the socket, and a request that promises more than it sends would block
            # here until the socket times out (#432 review, #442).
            timeout = DRAIN_TIMEOUT

            def log_message(self, fmt: str, *args: Any) -> None:   # never on stderr
                return

            def _send(self, code: int, body: bytes, content_type: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                # The page loads only its own two files (#576): same origin, nothing else.
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; style-src 'self'; "
                                 "script-src 'self'; connect-src 'self'")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _not_found(self) -> None:
                self._send(404, b'{"error":"not found"}', "application/json")

            def _drain(self) -> None:
                """Consume a request body this answer never looked at (#432 review).

                Answering a write without reading its body leaves unread bytes in the socket,
                and the close that follows resets the connection instead of ending it cleanly:
                the client gets ``WinError 10053`` / ``ECONNRESET`` rather than the 403 that was
                sent -- which is what made ``test_a_forged_or_expired_login_is_refused`` fail on
                Windows CI. Reading it first makes the close clean. Bounded, and never fatal:
                a refusal must not become an exception because the body was odd.
                """
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    return
                if 0 < length <= MAX_BODY_BYTES:
                    try:
                        self.rfile.read(length)
                    except (OSError, ValueError):
                        pass

            def _host_ok(self) -> bool:
                """Whether the request's ``Host`` is one this server answers for (#256 review).

                A page on a name that resolves to ``127.0.0.1`` is *same-origin* with this one,
                so it could read ``/state.json``; the bind address cannot tell them apart, and
                only the ``Host`` header can. Anything else is a 404 -- the same answer an
                unknown path gets, so the page's existence is not confirmed either.
                """
                given = str(self.headers.get("Host", "") or "").strip().lower()
                name = given.rsplit(":", 1)[0] if given.count(":") == 1 else given
                if server.requires_init and given in server.hosts:
                    return True
                return name in server.hosts or given in server.hosts

            def _admin_ok(self, what: str = "a memory read") -> bool:
                """Whether this request carries a valid admin ``initData``, wherever it came from.

                The state has a loopback exception (#258: the operator on the host is not a
                stranger); the memory does not (#344) -- so the check is repeated here rather
                than reusing the one that may have answered "yes" for a local request. Since
                #345 the state read also reports the answer (``admin``), which is what the page
                draws its controls from: a member's *valid* login is still not the admin's.
                """
                raw = str(self.headers.get(INIT_HEADER, "") or "")
                ok, why = verify_init_data(raw, bot_token=server.bot_token,
                                           admin_id=server.admin_id,
                                           now=time.time(), max_age=server.read_max_age)
                if not ok:
                    logger.info("web dashboard: refused %s (%s)", what, why)
                return ok

            def _local(self, *, write: bool) -> Tuple[bool, str, Optional[Any]]:
                """``(ok, why not, principal)`` for the loopback page's own token (§9, 2.5).

                With no ``authorize`` hook this is the plain dashboard: a loopback request is
                the operator's, exactly as before. With the desk's hook, the token is the door,
                and the hook itself refuses a remote peer or a rewritten ``Host`` (and, for a
                write, a cross-origin ``Origin``) -- so the token is never the only check.
                """
                if server.authorize is None:
                    return True, "ok", None
                peer = str(self.client_address[0]) if self.client_address else ""
                try:
                    principal, why = server.authorize(
                        peer=peer, host=str(self.headers.get("Host", "") or ""),
                        origin=str(self.headers.get("Origin", "") or ""),
                        authorization=str(self.headers.get("Authorization", "") or ""),
                        write=write)
                except Exception:                       # noqa: BLE001 - never on the wire
                    logger.warning("web dashboard: the local token check failed",
                                   exc_info=True)
                    return False, "the local token could not be checked", None
                return principal is not None, why, principal

            def _init_ok(self, query: str) -> Tuple[bool, str, Optional[Any], bool]:
                """``(ok, why not, local principal, local door)`` for a read.

                The loopback page is answered by the desk's own token when one is wired (§9);
                a public name still needs the Mini App's ``initData`` -- and a local token
                *presented* there is refused, never silently ignored, so a proxy that rewrote
                ``Host`` cannot fall back to an open loopback read. Reads use ``read_max_age``
                (#445): Telegram stamps the payload once, when the Mini App opens, and the page
                polls with it for as long as it stays open.
                """
                if not server.needs_init(self.headers.get("Host", "")):
                    ok, why, principal = self._local(write=False)
                    if not ok:
                        logger.info("web dashboard: refused a local read (%s)", why)
                    return ok, why, principal, True
                if server.authorize is not None and self.headers.get("Authorization"):
                    # §9: the token is accepted only when the TCP peer is loopback *and* Host
                    # is a loopback name. Let the hook answer, so the refusal says which rule
                    # failed instead of the token being quietly dropped for an initData check.
                    _ok, why, _principal = self._local(write=False)
                    if not _ok:
                        logger.info("web dashboard: refused a local token under Host %s (%s)",
                                    self.headers.get("Host", "?"), why)
                        return False, why, None, True
                raw = str(self.headers.get(INIT_HEADER, "") or "")
                if not raw:
                    for key, value in parse_qsl(query, keep_blank_values=True):
                        if key == "init":
                            raw = value
                ok, why = verify_init_data(raw, bot_token=server.bot_token,
                                           admin_id=server.admin_id,
                                           now=time.time(), max_age=server.read_max_age)
                if not ok:
                    logger.info("web dashboard: refused a request from %s (%s)",
                                self.headers.get("Host", "?"), why)
                return ok, why, None, False

            def do_GET(self) -> None:                       # noqa: N802 - http.server's name
                path, _, query = self.path.partition("?")
                if not self._host_ok():
                    self._not_found()
                    return
                if path in (PAGE_PATH, "/index.html"):
                    body = page_html(title=server.title, every=server.every)
                    self._send(200, body.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == SCRIPT_PATH:
                    self._send(200, APP_JS.encode("utf-8"),
                               "text/javascript; charset=utf-8")
                    return
                if path == STYLE_PATH:
                    self._send(200, STYLE_CSS.encode("utf-8"), "text/css; charset=utf-8")
                    return
                if path == MEMORY_PATH:
                    # Always behind the login, loopback included (#344): a bot's own notes are
                    # its private working memory. The login is checked **first**, so a stranger
                    # cannot tell a page with a memory hook from one without by 404 vs 403
                    # (review, #349) -- and only then does "is anything wired" get answered.
                    if not self._admin_ok():
                        self._send(403, json.dumps(
                            {"ready": False, "refused": "auth",
                             "text": "the admin's login is needed to read this"}).encode("utf-8"),
                            "application/json")
                        return
                    if server.memory is None:
                        self._not_found()
                        return
                    try:
                        text = server.memory()
                    except Exception:                       # noqa: BLE001 - never on the wire
                        self._send(503, b'{"ready":false,"text":"unavailable"}',
                                   "application/json")
                        return
                    body = json.dumps(memory_view(text=text),
                                      sort_keys=True, default=str)
                    self._send(200, body.encode("utf-8"), "application/json")
                    return
                if path == STATE_PATH:
                    ok, why, local, local_door = self._init_ok(query)
                    if not ok:
                        refused: Dict[str, Any] = {"error": "not the admin"}
                        if why.startswith("the payload is older than"):
                            # The page can still read; it only lost its login (#445). Say so,
                            # so the page shows the expired banner instead of freezing.
                            refused.update(refused="expired", text=EXPIRED_TEXT)
                        elif local_door:
                            # The local token's own words: they say whether it is missing, or
                            # the request is not from the loopback page (§9).
                            refused.update(refused="auth", text=why)
                        self._send(403, json.dumps(refused).encode("utf-8"),
                                   "application/json")
                        return
                    try:
                        chosen = topic_filter.from_query(dict(parse_qsl(
                            query, keep_blank_values=True)))
                        payload = dict(server.state(filters=chosen))
                        payload.setdefault("filters", filters_view(chosen))
                        # Whether this very request carries the admin's verified login: the
                        # page draws its controls enabled from *this*, never from the mere
                        # presence of some initData in its URL -- a member's login is valid
                        # and still not the admin's (review, #345). The desk's local token
                        # (§9) is the admin on this host, so it answers the same question.
                        is_admin = local is not None or self._admin_ok("a state read")
                        payload["admin"] = is_admin
                        if not is_admin:
                            payload.pop("inbox", None)
                    except Exception:                       # noqa: BLE001 - never on the wire
                        self._send(503, b'{"error":"unavailable"}', "application/json")
                        return
                    body = json.dumps(payload, sort_keys=True, default=str)
                    self._send(200, body.encode("utf-8"), "application/json")
                    return
                self._not_found()

            def do_HEAD(self) -> None:                      # noqa: N802
                self.do_GET()

            # -- the write path (#342) ---------------------------------------------------
            def _origin_ok(self) -> bool:
                """Whether a write comes from this page and nowhere else.

                A browser sends ``Origin`` on every cross-site ``POST``; a name that is not one
                this server answers for is another site's form or fetch, and it is refused
                before anything else happens. A request with no ``Origin`` (a script, a test)
                still faces the ``initData`` check below, which is the real door.
                """
                given = str(self.headers.get("Origin", "") or "").strip().lower()
                if not given:
                    return True
                name = urlsplit(given).netloc.lower()
                bare = name.rsplit(":", 1)[0] if name.count(":") == 1 else name
                return name in server.hosts or bare in server.hosts

            def _write(self, code: int, payload: Mapping[str, Any]) -> None:
                self._send(code, json.dumps(action_answer(payload), sort_keys=True)
                           .encode("utf-8"), "application/json")

            def do_POST(self) -> None:                      # noqa: N802
                path = self.path.partition("?")[0]
                if not self._host_ok():
                    self._drain()
                    self._not_found()
                    return
                if path != ACTION_PATH:
                    self._drain()
                    self._read_only()                       # every other path stays read-only
                    return
                if server.action is None:
                    self._drain()
                    self._read_only()                       # no controls wired: still a 405
                    return
                if not self._origin_ok():
                    self._drain()
                    self._write(403, {"ok": False, "refused": "origin",
                                      "text": "that origin may not write here"})
                    return
                # A write needs the admin's login -- the loopback included (#342). Where the
                # desk wired its local token (§9, 2.5) the loopback page answers with that
                # token (and the hook refuses a cross-origin Origin); a public name still
                # needs the Mini App's initData, and a write is never weaker than the state
                # read the same page already has to pass.
                if server.authorize is not None \
                        and not server.needs_init(self.headers.get("Host", "")):
                    ok, why, _ = self._local(write=True)
                elif server.init_max_age <= 0:
                    # A write fails closed: the age check is what makes a captured payload
                    # useless, and config refuses a window of 0 anyway (review, #347).
                    ok, why = False, "this page has no initData window to check"
                else:
                    ok, why = verify_init_data(str(self.headers.get(INIT_HEADER, "") or ""),
                                               bot_token=server.bot_token,
                                               admin_id=server.admin_id,
                                               now=time.time(), max_age=server.init_max_age)
                if not ok:
                    logger.info("web dashboard: refused a write (%s)", why)
                    self._drain()
                    aged = why.startswith("the payload is older than")
                    self._write(403, {"ok": False,
                                      "refused": "expired" if aged else "auth",
                                      "text": EXPIRED_TEXT if aged else why})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = -1
                if length < 0 or length > MAX_BODY_BYTES:
                    self._write(400, {"ok": False, "refused": "body",
                                      "text": "a write is a small JSON object"})
                    return
                try:
                    asked = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    self._write(400, {"ok": False, "refused": "body",
                                      "text": "the body is not JSON"})
                    return
                if not isinstance(asked, dict):
                    self._write(400, {"ok": False, "refused": "body",
                                      "text": "the body is not a JSON object"})
                    return
                try:
                    answer = server.action(asked)
                except Exception:                       # noqa: BLE001 - never on the wire
                    logger.warning("web dashboard: the action failed", exc_info=True)
                    self._write(503, {"ok": False, "refused": "failed",
                                      "text": "the action failed; the log has the reason"})
                    return
                self._write(200, dict(answer or {}))

            def _read_only(self) -> None:
                self._send(405, b'{"error":"read-only"}', "application/json")

            do_PUT = do_PATCH = do_DELETE = _read_only      # noqa: N815

        return Handler
