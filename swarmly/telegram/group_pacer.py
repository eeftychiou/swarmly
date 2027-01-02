"""One shared pacer for every post a bot makes to a group (#1038 slice 3).

Telegram allows a bot about 20 messages a minute in one group. Replies, cards, edits, pins
and the state store's posts all count against that one window, so they go through the same
:class:`GroupPacer` instead of the reply path alone.

Priority matters when many posts wait: lease writes go first (``PRIORITY_LEASE``), then cards,
replies, edits, pins and status posts (``PRIORITY_HIGH``), and bulk state writes wait behind
them (``PRIORITY_BULK``). A flood wait from any call (``note_flood``) holds every waiter until
it has passed.

Waiting uses the caller's sleeper and clock (no timer or background task): the head waiter
sleeps until the next slot is allowed, and higher-priority arrivals jump ahead of lower ones
already waiting.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, List, Optional

#: Lease writes, ahead of every other group post (#1064).
PRIORITY_LEASE = 0
#: Cards, replies, edits, pins and status posts.
PRIORITY_HIGH = 1
#: Bulk state-store writes (state lines/files, snapshots and their pins).
PRIORITY_BULK = 2

#: Telegram's group window: about 20 messages a minute, kept at 18 with headroom.
WINDOW_SECONDS = 60.0


class _Waiter:
    __slots__ = ("priority", "seq", "event")

    def __init__(self, priority: int, seq: int) -> None:
        self.priority = priority
        self.seq = seq
        self.event = asyncio.Event()


class GroupPacer:
    """A priority-aware, clock-driven pacer shared by one bot's group posts."""

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
                 limit: int = 18, gap: Any = 1.0,
                 window: float = WINDOW_SECONDS) -> None:
        self._clock = clock
        self._sleep = sleep or asyncio.sleep
        self._limit = max(1, int(limit))
        self._gap = gap
        self._window = float(window)
        self._sent: List[float] = []
        self._last = float("-inf")
        self._flood_until = float("-inf")
        self._waiters: List[_Waiter] = []
        self._seq = 0
        self._lock = asyncio.Lock()

    @property
    def flood_until(self) -> float:
        return self._flood_until

    def note_flood(self, seconds: float) -> None:
        """Hold every waiter for *seconds* from now (a 429 from any call)."""
        try:
            wait = float(seconds)
        except (TypeError, ValueError):
            return
        if wait > 0:
            now = float(self._clock())
            self._flood_until = max(self._flood_until, now + wait)

    def _wait_locked(self) -> float:
        now = float(self._clock())
        self._sent = [stamp for stamp in self._sent if now - stamp < self._window]
        waits: List[float] = []
        if self._flood_until > now:
            waits.append(self._flood_until - now)
        if len(self._sent) >= self._limit:
            waits.append(self._window - (now - self._sent[0]) + 0.05)
        gap = self._gap() if callable(self._gap) else self._gap
        gap = max(0.0, float(gap or 0.0))
        if gap and self._last > float("-inf") and now - self._last < gap:
            waits.append(gap - (now - self._last))
        return max(waits) if waits else 0.0

    def _stamp_locked(self) -> None:
        now = float(self._clock())
        self._last = now
        self._sent.append(now)
        self._sent = [stamp for stamp in self._sent if now - stamp < self._window]

    def _wake_next_locked(self) -> None:
        if self._waiters:
            self._waiters[0].event.set()

    def _remove_locked(self, waiter: _Waiter) -> bool:
        was_head = bool(self._waiters) and self._waiters[0] is waiter
        self._waiters = [item for item in self._waiters if item is not waiter]
        if was_head:
            self._wake_next_locked()
        return was_head

    async def acquire(self, priority: int = PRIORITY_HIGH) -> None:
        """Wait for and take the next slot allowed under the shared group window."""
        waiter = _Waiter(int(priority), 0)
        async with self._lock:
            self._seq += 1
            waiter.seq = self._seq
            self._waiters.append(waiter)
            self._waiters.sort(key=lambda item: (item.priority, item.seq))
        try:
            while True:
                wait: Optional[float] = None
                async with self._lock:
                    if self._waiters[0] is waiter:
                        wait = self._wait_locked()
                        if wait <= 0:
                            self._waiters.pop(0)
                            self._stamp_locked()
                            self._wake_next_locked()
                            return
                    else:
                        waiter.event.clear()
                if wait is not None:
                    before = float(self._clock())
                    await self._sleep(wait)
                    if float(self._clock()) <= before:
                        # A test sleeper that does not advance the clock: do not spin.
                        async with self._lock:
                            if self._waiters and self._waiters[0] is waiter:
                                self._waiters.pop(0)
                                self._stamp_locked()
                                self._wake_next_locked()
                                return
                else:
                    await waiter.event.wait()
        except asyncio.CancelledError:
            async with self._lock:
                self._remove_locked(waiter)
            raise
