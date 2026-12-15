"""Telegram poll/send observability: one aiogram request middleware (#704, #678 slice 1).

Swarmly never sees a ``GetUpdates`` failure: aiogram's poller catches every exception from
``getUpdates``, logs and retries internally. A request middleware on the bot's session sees
every Bot API call from both pollers (worker and desk) and every send path in one place,
without changing any call: results pass through unchanged, exceptions are re-raised as the
same object, with no sleep and no retry added.

On ``TelegramRetryAfter`` or ``TelegramConflictError`` the middleware writes one WARNING
line with the method, retry_after, host, PID, process start time, bot alias, a hash-prefix
token fingerprint (never the token), the configured polling timeout, and the seconds since
the previous ``getUpdates`` call returned. Two pollers on one token then read as two PIDs or
hosts sharing one fingerprint.

Successful calls are counted per UTC clock-hour bucket (last 24 hours retained) by method,
chat/topic and optional send kind (pulse / state / control / reply / other); failed calls
are counted by method and error class. This slice only observes: nothing is batched, dropped,
moved or rate-limited.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import hashlib
import logging
import os
import socket
import time
from typing import Any, Dict, List, Optional, Tuple

from aiogram.client.session.middlewares.base import BaseRequestMiddleware

logger = logging.getLogger(__name__)

#: Every kind a send site can label its call with; anything unset is ``other``.
SEND_KINDS = ("pulse", "state", "control", "reply", "other")
#: aiogram's default polling_timeout when start_polling is called with no argument.
DEFAULT_POLLING_TIMEOUT = 10.0
#: The clock starts when this process's module is imported; tests inject their own.
PROCESS_STARTED = time.time()
#: Error classes that carry the duplicate-poller signature.
_WATCH_ERRORS = ("TelegramRetryAfter", "TelegramConflictError")

_CURRENT_KIND: contextvars.ContextVar[str] = contextvars.ContextVar(
    "api_watch_kind", default="other")


def token_fingerprint(token: str) -> str:
    """First 8 hex chars of sha256(token): safe to log, never the token or a slice of it."""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()[:8]


@contextlib.contextmanager
def call_kind(kind: str):
    """Label the Bot API calls made inside this block ('pulse', 'state', ...)."""
    label = str(kind or "other").strip().lower() or "other"
    token = _CURRENT_KIND.set(label)
    try:
        yield
    finally:
        _CURRENT_KIND.reset(token)


def current_kind() -> str:
    return _CURRENT_KIND.get() or "other"


def _utc_text(moment: float) -> str:
    return datetime.datetime.fromtimestamp(float(moment), datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _hour_label(moment: float) -> str:
    """The UTC clock hour the counts cover, e.g. ``10:00Z`` (the bucket key)."""
    return datetime.datetime.fromtimestamp(float(moment), datetime.timezone.utc).strftime(
        "%H:00Z")


def _method_name(method: Any) -> str:
    name = getattr(method, "__api_method__", None)
    if isinstance(name, str) and name:
        return name
    raw = type(method).__name__
    return raw[:1].lower() + raw[1:] if raw else "unknown"


def _topic_of(method: Any) -> Tuple[Optional[Any], Optional[Any]]:
    chat_id = getattr(method, "chat_id", None)
    thread_id = getattr(method, "message_thread_id", None)
    if isinstance(chat_id, bool):
        chat_id = None
    if isinstance(thread_id, bool):
        thread_id = None
    return chat_id, thread_id


def _is_watch_error(exc: BaseException) -> bool:
    from aiogram.exceptions import TelegramConflictError, TelegramRetryAfter
    return isinstance(exc, (TelegramRetryAfter, TelegramConflictError))


def _top_text(counts: Dict[Any, int], *, limit: int = 6,
              label: Any = str) -> str:
    ordered = sorted(counts.items(), key=lambda item: (-item[1], str(item[0])))
    shown = [f"{label(name)} {count}" for name, count in ordered[:limit]]
    if len(ordered) > limit:
        shown.append("…")
    return " · ".join(shown)


class ApiWatch(BaseRequestMiddleware):
    """Request middleware that watches every Bot API call without altering it."""

    def __init__(self, alias: str = "", *, token: str = "", clock: Any = None,
                 hostname: Optional[str] = None, pid: Optional[int] = None,
                 started_at: Optional[float] = None,
                 polling_timeout: float = DEFAULT_POLLING_TIMEOUT) -> None:
        self.alias = str(alias or "")
        self._token = str(token or "")
        self._clock = clock or time.time
        self.hostname = hostname if hostname is not None else socket.gethostname()
        self.pid = os.getpid() if pid is None else int(pid)
        self.started_at = PROCESS_STARTED if started_at is None else float(started_at)
        self.polling_timeout = float(polling_timeout)
        #: hour start (UTC epoch seconds) -> raw counter key -> count, 24 hours kept.
        self._buckets: Dict[int, Dict[Tuple[Any, ...], int]] = {}
        self._last_get_updates_returned: Optional[float] = None

    # -- Bot API call path ------------------------------------------------------------
    async def __call__(self, make_request: Any, bot: Any, method: Any) -> Any:
        name = _method_name(method)
        started = float(self._clock())
        try:
            result = await make_request(bot, method)
        except Exception as exc:
            finished = float(self._clock())
            error_class = type(exc).__name__
            if _is_watch_error(exc):
                gap = (finished - self._last_get_updates_returned
                       if self._last_get_updates_returned is not None else None)
                self._log_watch_error(bot, name, exc, error_class, finished, gap)
            if name == "getUpdates":
                self._last_get_updates_returned = finished
            self._record(started, ("err", name, error_class))
            raise
        finished = float(self._clock())
        if name == "getUpdates":
            self._last_get_updates_returned = finished
        chat_id, thread_id = _topic_of(method)
        self._record(started, ("ok", name, chat_id, thread_id))
        self._record(started, ("kind", current_kind()))
        return result

    def _log_watch_error(self, bot: Any, method_name: str, exc: BaseException,
                         error_class: str, moment: float,
                         gap: Optional[float]) -> None:
        token = self._token or str(getattr(bot, "token", "") or "")
        retry = getattr(exc, "retry_after", None)
        retry_text = (str(int(retry)) if isinstance(retry, int)
                      and not isinstance(retry, bool) else str(retry)
                      if retry is not None else "none")
        gap_text = "none" if gap is None else f"{max(0.0, gap):.2f}s"
        logger.warning(
            "api watch: method=%s error=%s retry_after=%s host=%s pid=%s started=%s "
            "alias=%s fingerprint=%s poll_timeout=%g getupdates_gap=%s",
            method_name, error_class, retry_text, self.hostname, self.pid,
            _utc_text(self.started_at), self.alias, token_fingerprint(token),
            self.polling_timeout, gap_text)

    # -- rolling hour buckets ---------------------------------------------------------
    def _hour(self, moment: float) -> int:
        return int(float(moment) // 3600) * 3600

    def _prune(self, moment: float) -> None:
        hour = self._hour(moment)
        cutoff = hour - 23 * 3600              # keep the current hour + 23 earlier hours
        for old in [key for key in self._buckets if key < cutoff]:
            del self._buckets[old]

    def _record(self, moment: float, key: Tuple[Any, ...]) -> None:
        hour = self._hour(moment)
        bucket = self._buckets.setdefault(hour, {})
        bucket[key] = bucket.get(key, 0) + 1
        self._prune(moment)

    def _current(self, now: Optional[float] = None) -> Dict[Tuple[Any, ...], int]:
        moment = float(self._clock()) if now is None else float(now)
        self._prune(moment)
        return dict(self._buckets.get(self._hour(moment), {}))

    def buckets(self, now: Optional[float] = None) -> Dict[int, Dict[Tuple[Any, ...], int]]:
        """The retained one-hour buckets (at most 24), oldest first."""
        moment = float(self._clock()) if now is None else float(now)
        self._prune(moment)
        return {hour: dict(self._buckets[hour]) for hour in sorted(self._buckets)}

    def calls(self, now: Optional[float] = None
              ) -> Dict[Tuple[str, Optional[Any], Optional[Any]], int]:
        """Successful calls in the current one-hour bucket by (method, chat, thread)."""
        out: Dict[Tuple[str, Optional[Any], Optional[Any]], int] = {}
        for key, count in self._current(now).items():
            if key[0] == "ok":
                name = (key[1], key[2], key[3])
                out[name] = out.get(name, 0) + count
        return out

    def failures(self, now: Optional[float] = None) -> Dict[Tuple[str, str], int]:
        """Failed calls in the current one-hour bucket by (method, error class)."""
        out: Dict[Tuple[str, str], int] = {}
        for key, count in self._current(now).items():
            if key[0] == "err":
                name = (key[1], key[2])
                out[name] = out.get(name, 0) + count
        return out

    def kinds(self, now: Optional[float] = None) -> Dict[str, int]:
        """Successful calls in the current one-hour bucket by send kind."""
        out: Dict[str, int] = {}
        for key, count in self._current(now).items():
            if key[0] == "kind":
                out[str(key[1])] = out.get(str(key[1]), 0) + count
        return out

    def status_line(self, now: Optional[float] = None) -> str:
        """One line for /status: current UTC clock-hour calls by method, topic and kind,
        plus 429s and conflicts (the hour is named so it is not read as a rolling 60 min)."""
        moment = float(self._clock()) if now is None else float(now)
        label = _hour_label(moment)
        calls = self.calls(now=moment)
        failures = self.failures(now=moment)
        if not calls and not failures:
            return f"api since {label}: no calls yet"
        total = sum(calls.values())
        by_method: Dict[str, int] = {}
        by_topic: Dict[str, int] = {}
        for (method, chat_id, thread_id), count in calls.items():
            by_method[method] = by_method.get(method, 0) + count
            if chat_id is not None:
                if chat_id > 0:
                    topic = "dm"
                elif thread_id is not None:
                    topic = f"tg-{thread_id}"
                else:
                    topic = "general"
                by_topic[topic] = by_topic.get(topic, 0) + count
        retries = sum(count for (method, error), count in failures.items()
                      if error == "TelegramRetryAfter")
        conflicts = sum(count for (method, error), count in failures.items()
                        if error == "TelegramConflictError")
        others = sum(count for (method, error), count in failures.items()
                     if error not in _WATCH_ERRORS)
        parts: List[str] = []
        head = f"api since {label}: {total} calls"
        methods_text = _top_text(by_method)
        if methods_text:
            head += f" ({methods_text})"
        parts.append(head)
        if by_topic:
            parts.append(f"topics ({_top_text(by_topic)})")
        kinds = self.kinds(now=moment)
        if kinds:
            parts.append(f"kinds ({_top_text(kinds)})")
        parts.append(f"429s {retries}")
        parts.append(f"conflicts {conflicts}")
        if others:
            parts.append(f"errors {others}")
        return ", ".join(parts)


def _register(manager: Any, watch: ApiWatch) -> None:
    register = getattr(manager, "register", None)
    if callable(register):
        register(watch)
        return
    if callable(manager):
        manager(watch)
        return
    append = getattr(manager, "append", None)
    if callable(append):
        append(watch)
        return
    raise TypeError("bot session middleware manager cannot register a middleware")


def install(bot: Any, *, alias: str = "", watch: Optional[ApiWatch] = None,
            **options: Any) -> Optional[ApiWatch]:
    """Register one ApiWatch on *bot*'s session, idempotently per alias and session.

    A restart in the same process reuses the registered watch (counts do not double); a new
    bot/session receives the same watch when passed, so its counters carry on.
    """
    session = getattr(bot, "session", None)
    manager = getattr(session, "middleware", None)
    if manager is None:
        return watch
    try:
        iterator = getattr(manager, "__iter__", None)
        existing = list(iterator()) if callable(iterator) else list(manager)
    except Exception:                                  # noqa: BLE001 - an odd test double
        existing = []
    for found in existing:
        if isinstance(found, ApiWatch) and found.alias == str(alias or ""):
            return found
    chosen = watch if watch is not None else ApiWatch(alias=alias, **options)
    _register(manager, chosen)
    return chosen
