"""Messages taken for a turn but not yet answered, kept on disk so a restart replays them.

Live, round 4: Claudebot had a reply ready to post and a peer's hand-off queued behind it
when its transport was restarted. Both were in memory only, Telegram had already handed the
updates over, and the swarm stalled for the night with every bot waiting on another.

A message is written here the moment the channel accepts it for a turn (queued or not) and
removed when the channel is done with it: the reply was posted, or the turn chose silence, or
the message was dropped on purpose (/stop). Whatever is still here at start was
interrupted, and the channel runs it again. That is at-least-once, never at-most-once: a
crash between posting a reply and removing its entry repeats one turn, which is the cheap side
of the trade. Commands are never written here (they are answered by the transport), and
neither are a bot's own briefs, which have their own durable stores (wake timers, topics).
A message sent while the bot is paused is kept in :class:`PausedQueue` (24 h expiry) and
delivered on resume, not here.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import fields
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger("swarmly.telegram.inbox")

#: An interrupted message older than this is not run again: the work has moved on.
MAX_AGE_SECONDS = 12 * 3600
#: Bounded: a transport that keeps failing must not build an unbounded file.
MAX_ENTRIES = 50
#: How many times one interrupted message may be started again (issue #84). One resume, then
#: the record is dropped and the stall reported: a resume that is itself cut off must never
#: become a restart loop.
MAX_REPLAYS = 1
#: An interrupted turn older than this is **reported**, never resumed (issue #103): restarting
#: work an hour after it was cut off means acting on a topic that has moved on -- the peer who
#: asked has re-sent it, or done it itself, or the item has landed. Well inside MAX_AGE_SECONDS,
#: which is when an entry is dropped without a word.
RESUME_MAX_AGE_SECONDS = 3600.0

#: A message queued while paused is delivered on resume only within this window (24 hours).
PAUSE_MAX_AGE_SECONDS = 24 * 3600.0
#: Bounded like the inbox: a very long pause cannot grow the queue without end.
PAUSE_MAX_ENTRIES = 50

#: The ChannelEvent fields a replay needs. ``raw`` (an aiogram object) is not kept.
_FIELDS = ("text", "chat_id", "author_id", "author_username", "author_is_bot", "message_id",
           "replies_to_bot", "thread_id", "topic_name", "topic_name_current", "attachments",
           "handoff", "reassembled", "message_at")


def _event_data(event: Any) -> Dict[str, Any]:
    """The JSON-safe ChannelEvent fields one queued/replayed entry keeps."""
    data = {name: getattr(event, name, None) for name in _FIELDS}
    try:
        json.dumps(data)
    except (TypeError, ValueError):
        data["attachments"] = []          # a file handle or the like: the text still counts
    return data


def entry_key(chat_id: Any, message_id: Any) -> str:
    return f"{chat_id}:{message_id}"


class Inbox:
    """``{chat:message -> {"at": wall time, "event": {...}}}`` in one JSON file."""

    def __init__(self, path: Optional[Path], *, clock: Callable[[], float] = time.time,
                 resume_max_age: float = RESUME_MAX_AGE_SECONDS):
        self.path = path
        self.clock = clock
        self.resume_max_age = float(resume_max_age)
        self._entries: Dict[str, Dict[str, Any]] = self._load()
        #: A claim whose resume is still running. A second ``start()`` in the same process
        #: (a re-entered start, a test that starts twice) must not spend a second try (#103).
        self._claiming = False

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if self.path is None or not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("inbox: %s is unreadable; starting empty", self.path)
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items()
                if isinstance(v, dict) and isinstance(v.get("event"), dict)}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(self.path.suffix + ".tmp")
            temp.write_text(json.dumps(self._entries, ensure_ascii=False), encoding="utf-8")
            temp.replace(self.path)
        except (OSError, TypeError, ValueError):
            logger.warning("inbox: could not save %s", self.path, exc_info=True)

    def record(self, event: Any) -> bool:
        """Keep *event* until :meth:`done`. False when it has no message id to key on."""
        message_id = getattr(event, "message_id", None)
        if message_id is None or getattr(event, "self_task", False):
            return False
        data = _event_data(event)
        self._entries[entry_key(event.chat_id, message_id)] = {"at": self.clock(), "event": data}
        if len(self._entries) > MAX_ENTRIES:
            oldest = sorted(self._entries, key=lambda k: self._entries[k].get("at", 0))
            for key in oldest[:len(self._entries) - MAX_ENTRIES]:
                self._entries.pop(key, None)
        self._save()
        return True

    def done(self, chat_id: Any, message_id: Any) -> None:
        if self._entries.pop(entry_key(chat_id, message_id), None) is not None:
            self._save()

    def drop_record(self, entry: Dict[str, Any]) -> bool:
        """Remove exactly the record handed back by :meth:`claim_replay` (#104 review).

        `done(chat, message)` cannot close a record whose trouble *is* a missing chat or message
        id, and guessing at ids is how one bot's record deletes another's. Dropping by identity
        is the honest version.
        """
        for key, candidate in list(self._entries.items()):
            if candidate is not entry:
                continue
            self._entries.pop(key, None)
            self._save()
            return True
        return False

    def __contains__(self, key: Tuple[Any, Any]) -> bool:
        return entry_key(*key) in self._entries

    def claim_replay(self, *, limit: int = 1
                      ) -> Tuple[List[Tuple[int, Dict[str, Any]]], List[Dict[str, Any]]]:
        """Split what a restart interrupted into "run it again" and "give up" (issue #84).

        The first restart after a turn was cut off runs it again; if *that* try is cut off too,
        the record is dropped rather than replayed a third time, and the caller is told which
        item to give up on. A turn that ended normally removed its entry (:meth:`done`), so
        nothing is left to count.

        The try is counted **before** the replay starts, not after: a process killed halfway
        through its second attempt must not be able to claim a third.
        """
        if self._claiming:
            return [], []               # a resume from an earlier claim is still running
        now = self.clock()
        runnable: List[Tuple[int, Dict[str, Any]]] = []
        dropped: List[Dict[str, Any]] = []
        forgotten: List[str] = []          # older than MAX_AGE_SECONDS: dropped without a word
        for key, entry in sorted(self._entries.items(), key=lambda kv: kv[1].get("at", 0)):
            age = now - float(entry.get("at", 0) or 0)
            if not (0 <= age <= MAX_AGE_SECONDS):
                forgotten.append(key)
                continue
            attempts = int(entry.get("attempts", 0) or 0)
            if attempts >= MAX_REPLAYS:
                dropped.append(dict(entry, reason="twice"))
                self._entries.pop(key, None)
                continue
            if age > self.resume_max_age:
                # Too old to be worth restarting, but somebody has to hear about it (#103).
                dropped.append(dict(entry, reason="aged"))   # not "stale": nothing else is
                self._entries.pop(key, None)
                continue
            if len(runnable) >= max(1, limit):
                continue                # next tick: untouched, and not yet counted against it
            entry["attempts"] = attempts + 1
            runnable.append((entry["attempts"], entry))
        if runnable:
            self._claiming = True
        for key in forgotten:
            self._entries.pop(key, None)
        if forgotten:
            logger.info("inbox: dropped %d interrupted message(s) older than %d h",
                        len(forgotten), MAX_AGE_SECONDS // 3600)
        if dropped or runnable:
            self._save()
        return runnable, dropped

    def interrupted(self) -> List[Dict[str, Any]]:
        """What a restart would resume, oldest first -- **read-only** (issue #103).

        It counts nothing and drops nothing, so asking twice spends nothing: only
        :meth:`claim_replay` may spend a try, and only the start path calls it.
        """
        now = self.clock()
        fresh = []
        for _key, entry in sorted(self._entries.items(), key=lambda kv: kv[1].get("at", 0)):
            age = now - float(entry.get("at", 0) or 0)
            if 0 <= age <= self.resume_max_age:
                # The same age the claim uses: what this reports is exactly what a restart
                # would resume, so the read and the claim cannot disagree (#105).
                fresh.append(entry["event"])
        return fresh

    def released(self) -> None:
        """The claimed resume finished: the next claim may run (#103, one at a time)."""
        self._claiming = False

    def claiming(self) -> bool:
        return self._claiming

    def attempts(self, chat_id: Any, message_id: Any) -> int:
        """How many times this message has been started (0 until a restart resumes it)."""
        entry = self._entries.get(entry_key(chat_id, message_id)) or {}
        return int(entry.get("attempts", 0) or 0)


class PausedQueue:
    """Messages sent while the bot is paused, kept until it resumes (within 24 hours).

    A paused bot is reachable on Telegram but takes no turns; a message aimed at it must not
    vanish while the admin has everything paused. This durable FIFO stores the event with its
    arrival wall time; :meth:`take` yields the oldest fresh entry (dropping entries older than
    ``max_age``) so the channel can deliver them on ``/resume``. Unlike :class:`Inbox`, these
    entries are never replayed by a restart while the bot is still paused: the freeze persists
    and the queue waits for the resume.
    """

    def __init__(self, path: Optional[Path], *, clock: Callable[[], float] = time.time,
                 max_age: float = PAUSE_MAX_AGE_SECONDS,
                 max_entries: int = PAUSE_MAX_ENTRIES) -> None:
        self.path = path
        self.clock = clock
        self.max_age = float(max_age)
        self.max_entries = max(1, int(max_entries))
        self._entries: List[Dict[str, Any]] = self._load()

    def _load(self) -> List[Dict[str, Any]]:
        if self.path is None or not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("paused queue: %s is unreadable; starting empty", self.path)
            return []
        raw = data.get("entries") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return []
        entries: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get("event"), dict):
                continue
            try:
                at = float(item.get("at"))
            except (TypeError, ValueError):
                continue
            if not (at == at and abs(at) != float("inf")):
                continue
            entry: Dict[str, Any] = {"at": at, "event": dict(item["event"])}
            if item.get("key") is not None:
                entry["key"] = str(item["key"])
            entries.append(entry)
        return entries

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            if not self._entries:
                self.path.unlink(missing_ok=True)
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(self.path.suffix + ".tmp")
            temp.write_text(json.dumps({"entries": self._entries}, ensure_ascii=False),
                            encoding="utf-8")
            temp.replace(self.path)
        except (OSError, TypeError, ValueError):
            logger.warning("paused queue: could not save %s", self.path, exc_info=True)

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, event: Any, *, now: Optional[float] = None) -> bool:
        """Queue *event*; a re-delivered message id already queued is kept once."""
        moment = self.clock() if now is None else float(now)
        message_id = getattr(event, "message_id", None)
        key = entry_key(event.chat_id, message_id) if message_id is not None else None
        if key is not None and any(item.get("key") == key for item in self._entries):
            return True
        entry: Dict[str, Any] = {"at": moment, "event": _event_data(event)}
        if key is not None:
            entry["key"] = key
        self._entries.append(entry)
        if len(self._entries) > self.max_entries:
            self._entries.sort(key=lambda item: float(item.get("at", 0) or 0))
            dropped = len(self._entries) - self.max_entries
            self._entries = self._entries[dropped:]
            logger.warning("paused queue: %d oldest message(s) dropped (ceiling %d)",
                           dropped, self.max_entries)
        self._save()
        return True

    def take(self, *, now: Optional[float] = None
             ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Pop the oldest fresh entry; drop (and return) any entries older than max_age."""
        moment = self.clock() if now is None else float(now)
        expired: List[Dict[str, Any]] = []
        while self._entries:
            oldest = min(range(len(self._entries)),
                         key=lambda i: float(self._entries[i].get("at", 0) or 0))
            entry = self._entries.pop(oldest)
            if moment - float(entry.get("at", 0) or 0) > self.max_age:
                expired.append(entry)
                continue
            self._save()
            return entry, expired
        if expired:
            self._save()
        return None, expired

    def topics(self) -> List[Tuple[Any, Any]]:
        """``(chat_id, thread_id)`` of each topic with queued entries, oldest first."""
        oldest: Dict[Tuple[Any, Any], float] = {}
        for entry in self._entries:
            data = entry.get("event") or {}
            key = (data.get("chat_id"), data.get("thread_id"))
            at = float(entry.get("at", 0) or 0)
            if key not in oldest or at < oldest[key]:
                oldest[key] = at
        return [topic for topic, _ in sorted(oldest.items(), key=lambda item: item[1])]

    def take_for(self, chat_id: Any, thread_id: Any, *, now: Optional[float] = None
                 ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Pop the oldest fresh entry of one topic; drop its entries older than max_age."""
        moment = self.clock() if now is None else float(now)
        expired: List[Dict[str, Any]] = []
        while self._entries:
            matches = [index for index, item in enumerate(self._entries)
                       if (item.get("event") or {}).get("chat_id") == chat_id
                       and (item.get("event") or {}).get("thread_id") == thread_id]
            if not matches:
                break
            oldest = min(matches, key=lambda index: float(
                self._entries[index].get("at", 0) or 0))
            entry = self._entries.pop(oldest)
            if moment - float(entry.get("at", 0) or 0) > self.max_age:
                expired.append(entry)
                continue
            self._save()
            return entry, expired
        if expired:
            self._save()
        return None, expired

    def restore(self, entry: Mapping[str, Any]) -> None:
        """Put an entry from :meth:`take`/``take_for`` back, keeping its arrival time and place.

        A drain interrupted by another pause returns the entries whose turns had not started
        yet, so the 24 h window and the oldest-first order do not change."""
        at = float(entry.get("at", 0.0) or 0.0)
        restored: Dict[str, Any] = {"at": at, "event": dict(entry.get("event") or {})}
        if entry.get("key") is not None:
            restored["key"] = str(entry["key"])
        self._entries.append(restored)
        self._entries.sort(key=lambda item: float(item.get("at", 0) or 0))
        if len(self._entries) > self.max_entries:
            dropped = len(self._entries) - self.max_entries
            self._entries = self._entries[dropped:]
            logger.warning("paused queue: %d oldest message(s) dropped (ceiling %d)",
                           dropped, self.max_entries)
        self._save()

    def clear(self) -> None:
        self._entries = []
        self._save()


def event_from(data: Dict[str, Any], event_type: Any) -> Any:
    """Rebuild a ChannelEvent from what :meth:`Inbox.record` kept."""
    known = {f.name for f in fields(event_type)}
    return event_type(**{k: v for k, v in data.items() if k in known})
