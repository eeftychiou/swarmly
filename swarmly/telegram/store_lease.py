"""The coordinator lease on the shared state store (topic registry, phase 3).

The store's ``lease`` key **is** the coordinator lease, in place of the gitbus claims in
``.agents/leases``: on a bot that runs the store there is no other lease, and the flag that used
to choose between them is gone (#472). The transport's lease logic (``check_lease``: renew,
bootstrap, succession, the named coordinator's reclaim, ``lease_fence``) is unchanged: it
talks to :class:`StoreLease`, which has the same small interface as
:class:`~swarmly.telegram.lease.LeaseStore` -- ``refresh``, ``state``, ``claim``,
``yield_lease``, ``ttl_seconds`` -- and is called from worker threads exactly as that one is.

What changes is where the decision is made. The fold (``swarmly/state/log.py``) gives one
winner per term by message order, judges expiry by Telegram's clock, and fences every
lease-holder write by term. Times cross the boundary converted: the fold keeps server time,
the transport compares against its own clock, so ``state()`` reports ``expires_at`` in the
bot's own clock (server expiry minus the offset the store measures).

A bot with no store keeps the gitbus lease; one that runs the store takes the fold's lease, and
``/state`` names the holder and its term. The shadow mode that compared the two is gone with the
flag (#472, phase 9c).
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass
from typing import Any, Optional

from swarmly.telegram.lease import LeaseError, LeaseState
from swarmly.state import keys as K
from swarmly.state.log import PROJECT_LEASE_TTL_DEFAULT, project_lease_ttl

logger = logging.getLogger("swarmly.telegram.store_lease")

#: A store call from a worker thread waits at most this long for the event loop.
CALL_SECONDS = 20.0

#: Timeout classes across the worker/asyncio boundary (distinct on Python 3.10).
_LEASE_TIMEOUTS = (TimeoutError, FuturesTimeout, asyncio.TimeoutError)


def _on_running_loop(loop: Any) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


def _run_on_loop(loop: Any, make: Any) -> Any:
    """Run a store coroutine (``make()`` builds it) from a worker thread, or directly in a
    test with no running loop. On the loop itself a blocking call would deadlock: refused.

    A call that waits past :data:`CALL_SECONDS` is cancelled before the timeout is raised
    (#1064): left in the event loop it could land a lease write later, beside the next
    renewal. Cancellation only stops a call that is still waiting (for example in the
    pacer); it cannot recall a send already in flight or undo a line posted before a
    confirm wait.
    """
    if loop is None:
        raise LeaseError("the store lease has no event loop yet")
    if _on_running_loop(loop):
        raise LeaseError("a blocking store call on the event loop")
    if not loop.is_running():
        return loop.run_until_complete(make())
    future = asyncio.run_coroutine_threadsafe(make(), loop)
    try:
        return future.result(CALL_SECONDS)
    except _LEASE_TIMEOUTS:
        future.cancel()
        raise


@dataclass
class StoreClaim:
    """What ``check_lease`` reads off a claim: its term, holder, renewal and expiry times."""

    term: int
    alias: str
    expires_at: float
    renews_at: float = 0.0
    nonce: str = ""
    yielded: bool = False


class StoreLease:
    """The lease interface of ``LeaseStore``, backed by the shared state store."""

    def __init__(self, store: Any, loop: asyncio.AbstractEventLoop, *, alias: str,
                 ttl_seconds: float = 600.0, clock: Any = None,
                 aliases: Any = ()) -> None:
        self.store = store
        #: The swarm's aliases as configured ("Claudebot"): the store keeps them lower-case,
        #: and presence, the named coordinator and the notices look them up as configured.
        self._names = {str(a).strip().lower(): str(a).strip() for a in (*aliases, alias) if a}
        self.loop = loop
        self.alias = alias
        self.ttl_seconds = float(ttl_seconds)
        self.clock = clock or store.clock
        self.old_releases: tuple = ()

    # -- calls into the loop ---------------------------------------------------------------
    def _on_loop(self) -> bool:
        return _on_running_loop(self.loop)

    def _run(self, make: Any) -> Any:
        return _run_on_loop(self.loop, make)

    def _offset(self) -> float:
        """Server time minus this bot's clock, as the store measures it."""
        return float(self.store.server_now()) - float(self.store.clock())

    # -- the LeaseStore interface ----------------------------------------------------------
    def refresh(self, *, force: bool = False) -> bool:
        """True when the store can answer. Lines are folded as they arrive, so on the event
        loop (the fence of a round write, the GitHub poll) the fold is already current and
        no blocking call is needed; from a worker thread the store also pulls files and
        re-reads the pin if it fell behind."""
        if self.store is None or not getattr(self.store, "ready", False):
            return False
        if self._on_loop():
            return True
        try:
            self._run(self.store.refresh)
            return True
        except Exception:                              # noqa: BLE001 - no answer, no authority
            logger.warning("store lease: refresh failed", exc_info=True)
            return False

    def state(self, *, now: Optional[float] = None) -> LeaseState:
        if self.store is None or not getattr(self.store, "ready", False):
            return LeaseState(status="unreadable", term=0, holder="", expires_at=0.0)
        lease = self.store.lease()
        if lease.term <= 0:
            return LeaseState(status="absent", term=0, holder="", expires_at=0.0)
        entry = self.store.log.entries.get("lease")
        renewed = float(entry.at) if entry is not None else 0.0
        offset = self._offset()
        local_expiry = float(lease.expires_at) - offset
        # A yield keeps the old holder's name with expiry 0, as gitbus does.
        holder = str(lease.holder or (entry.writer if entry is not None else "") or "")
        holder = self._names.get(holder.lower(), holder)   # "claudebot" -> "Claudebot"
        yielded = not lease.holder
        claim = StoreClaim(term=lease.term, alias=holder,
                           expires_at=0.0 if yielded else local_expiry,
                           renews_at=renewed - offset, yielded=yielded)
        return LeaseState(status="ok", term=lease.term, holder=holder,
                          expires_at=0.0 if yielded else local_expiry, claim=claim)

    def claim(self, *, term: Optional[int] = None, now: Optional[float] = None,
              promoted: bool = False) -> StoreClaim:
        current = self.state(now=now)
        if current.status == "unreadable":
            raise LeaseError("the store lease could not be read; refusing to claim blind")
        wanted = current.term if term is None else int(term)
        if wanted < current.term:
            raise LeaseError(f"term {wanted} is behind {current.term}; a lease never goes back")
        value = {"holder": self.store.alias, "term": max(wanted, 1), "ttl": self.ttl_seconds}
        if promoted:
            value["promoted"] = True
        result = self._run(lambda: self.store.write("lease", value, confirm=True))
        if not result.applied:
            raise LeaseError(f"the store refused the claim for term {value['term']}: "
                             f"{result.reason}")
        fresh = self.state()
        return fresh.claim or StoreClaim(term=value["term"], alias=self.store.alias,
                                         expires_at=fresh.expires_at)

    def yield_lease(self, *, reason: str = "", now: Optional[float] = None,
                    term: Optional[int] = None) -> None:
        current = self.state(now=now)
        wanted = current.term if term is None else int(term)
        if current.holder.strip().lower() != self.store.alias or wanted != current.term \
                or not current.live(float(self.store.clock())):
            return                                     # nothing of ours to give up
        result = self._run(lambda: self.store.write("lease", {"holder": None, "term": wanted}))
        if not result.applied:
            raise LeaseError(f"the store refused the yield of term {wanted}: {result.reason}")
        logger.info("store lease: yielded term %d (%s)", wanted, reason or "no reason given")


# -- the per-project lease (dashboard v2 §6.3, 5.3a / #642) --------------------------------


def project_lease_key(project: str) -> str:
    """The store key holding *project*'s lease: ``lease/<key>`` (#642)."""
    return K.lease(str(project or "").strip())


@dataclass
class ProjectClaim:
    """One claim on a project lease, on the same terms as a ``StoreClaim``."""

    term: int
    alias: str
    expires_at: float
    renews_at: float = 0.0
    #: The holder gave the lease up at a boundary: the term stays, the claim is not live.
    yielded: bool = False


class ProjectLease:
    """One project's lease: the single ``lease/<key>`` record, claimed by compare-and-set.

    The key is anyone's to write (``state/keys.py``), so the store's compare-and-set is the
    winner rule: two claims against one version leave the earlier position, and the other
    write is refused. Term, TTL and membership are this class's: a claim takes the next term
    only after the current one lapsed, a renewal rewrites the same term later, and a non-member
    never writes. Since #673 the fold enforces the same rules on every reader (non-member and
    another bot's name refused, holder-only renewal, no live-term steal, expired/yielded terms
    free), and #679 caps the TTL at 7200 s (twice the default takeover); this class's
    checks are the fast path, the fold is the backstop. The client writes the capped value
    and reads a legacy record at the cap too (#682), so a large ``takeover_minutes`` cannot
    make every claim refused.
    """

    def __init__(self, store: Any, loop: asyncio.AbstractEventLoop, *, project: str,
                 members: Any, ttl_seconds: float = 600.0, clock: Any = None) -> None:
        self.store = store
        self.loop = loop
        self.project = str(project or "").strip()
        # The fold refuses a claim above PROJECT_LEASE_TTL_MAX, so the client writes the
        # clamped value rather than a ttl the store would reject (#682).
        self.ttl_seconds = project_lease_ttl(ttl_seconds)
        self.clock = clock or store.clock
        self._names = {K.norm(a): str(a).strip() for a in members if str(a).strip()}

    # -- calls into the loop (the same boundary as StoreLease) -----------------------------
    def _on_loop(self) -> bool:
        return _on_running_loop(self.loop)

    def _run(self, make: Any) -> Any:
        return _run_on_loop(self.loop, make)

    def _offset(self) -> float:
        """Server time minus this bot's clock, as the store measures it."""
        return float(self.store.server_now()) - float(self.store.clock())

    def refresh(self, *, force: bool = False) -> bool:
        """True when the store can answer; from a worker thread it also folds new lines.

        A timeout propagates so the beat can treat a live holder as unknown (#1148); other
        failures return False and refuse to claim blind.
        """
        if self.store is None or not getattr(self.store, "ready", False):
            return False
        if self._on_loop():
            return True
        try:
            self._run(self.store.refresh)
            return True
        except _LEASE_TIMEOUTS:
            raise
        except Exception:                              # noqa: BLE001 - no answer, no authority
            logger.warning("project lease: refresh failed", exc_info=True)
            return False

    # -- the lease -------------------------------------------------------------------------
    def state(self, *, now: Optional[float] = None) -> LeaseState:
        """The claim on ``lease/<key>``: its holder and term, expired when its TTL is up."""
        if self.store is None or not getattr(self.store, "ready", False):
            return LeaseState(status="unreadable", term=0, holder="", expires_at=0.0)
        moment = float(self.clock() if now is None else now)
        offset = self._offset()
        entry = self.store.log.entries.get(project_lease_key(self.project))
        if entry is None or not isinstance(entry.value, dict):
            return LeaseState(status="absent", term=0, holder="", expires_at=0.0)
        term = int(entry.value.get("term") or 0)
        # The same helper the fold uses, so a legacy over-cap record is read as expired by
        # both instead of one saying live and the other saying lapsed (#682 review).
        ttl = project_lease_ttl(entry.value.get("ttl"), PROJECT_LEASE_TTL_DEFAULT)
        raw = str(entry.value.get("holder") or "").strip()
        holder = self._names.get(K.norm(raw), raw)
        if term <= 0 or ttl <= 0 or not holder:
            return LeaseState(status="absent", term=0, holder="", expires_at=0.0)
        claim = ProjectClaim(term=term, alias=holder,
                             expires_at=float(entry.at) + ttl - offset,
                             renews_at=float(entry.at) - offset,
                             yielded=bool(entry.value.get("yielded")))
        if claim.yielded:
            # A handed-back lease keeps its term for the record but is nobody's to renew.
            return LeaseState(status="ok", term=term, holder=holder, expires_at=0.0,
                              claim=claim)
        return LeaseState(status="ok", term=term, holder=holder,
                          expires_at=claim.expires_at, claim=claim)

    def holds(self, alias: str, *, now: Optional[float] = None) -> bool:
        """Whether *alias* holds the project lease right now."""
        return self.state(now=now).holds(alias, float(self.clock() if now is None else now))

    def claim(self, alias: str, *, term: Optional[int] = None,
              now: Optional[float] = None) -> ProjectClaim:
        """Claim or renew the lease for *alias*, a member; a live holder is never displaced."""
        name = K.norm(alias)
        if name not in self._names:
            raise LeaseError(f"{alias} is not a member of project {self.project}")
        moment = float(self.clock() if now is None else now)
        if not self.refresh():
            raise LeaseError(f"the project lease of {self.project} could not be read; "
                             "refusing to claim blind")
        current = self.state(now=moment)
        if current.status == "unreadable":
            raise LeaseError(f"the project lease of {self.project} could not be read; "
                             "refusing to claim blind")
        held = current.live(moment)
        if held and K.norm(current.holder) != name:
            raise LeaseError(f"the project lease of {self.project} is held by "
                             f"{current.holder} until {current.expires_at:.0f}")
        if term is None:
            wanted = current.term if (held and K.norm(current.holder) == name) \
                else current.term + 1
        else:
            wanted = int(term)
        if wanted < current.term:
            raise LeaseError(f"term {wanted} is behind {current.term}; a lease never goes back")
        value = {"holder": self._names[name], "term": max(wanted, 1),
                 "ttl": self.ttl_seconds, "project": self.project}
        result = self._run(lambda: self.store.write(
            project_lease_key(self.project), value, confirm=True))
        if not result.applied:
            raise LeaseError(f"the store refused {alias}'s claim on {self.project}: "
                             f"{result.reason}")
        fresh = self.state(now=moment)
        if not (fresh.live(moment) and K.norm(fresh.holder) == name
                and fresh.term == wanted):
            raise LeaseError(f"{alias} lost the {self.project} claim to "
                             f"{fresh.holder or 'nobody'}")
        return fresh.claim or ProjectClaim(term=wanted, alias=self._names[name],
                                           expires_at=fresh.expires_at)

    def yield_lease(self, alias: str, *, now: Optional[float] = None) -> None:
        """Give the lease up at a boundary, keeping the term for the record (#643).

        The next claim (the returning coordinator's) takes the term after it; a yield is
        never a way to keep the lease, so it writes the same term with ``yielded`` set. Only
        the live holder may yield: a stale or non-holder write is refused.
        """
        name = K.norm(alias)
        if name not in self._names:
            raise LeaseError(f"{alias} is not a member of project {self.project}")
        moment = float(self.clock() if now is None else now)
        current = self.state(now=moment)
        if not (current.live(moment) and K.norm(current.holder) == name):
            raise LeaseError(f"{alias} does not hold the project lease of {self.project}")
        value = {"holder": self._names[name], "term": current.term,
                 "ttl": self.ttl_seconds, "project": self.project, "yielded": True}
        result = self._run(lambda: self.store.write(
            project_lease_key(self.project), value, confirm=True))
        if not result.applied:
            raise LeaseError(f"the store refused {alias}'s yield of {self.project}: "
                             f"{result.reason}")
        fresh = self.state(now=moment)
        if fresh.live(moment) or not getattr(fresh.claim, "yielded", False):
            raise LeaseError(f"{alias} could not yield the {self.project} lease")

    def renew(self, alias: str, *, now: Optional[float] = None) -> ProjectClaim:
        """Write the same term again: a later store op, a later expiry."""
        name = K.norm(alias)
        if name not in self._names:
            raise LeaseError(f"{alias} is not a member of project {self.project}")
        moment = float(self.clock() if now is None else now)
        current = self.state(now=moment)
        if not (current.live(moment) and K.norm(current.holder) == name):
            raise LeaseError(f"{alias} does not hold the project lease of {self.project}")
        return self.claim(alias, term=current.term, now=moment)

    def claim_or_renew(self, alias: str, *, now: Optional[float] = None,
                       renew_seconds: float = 120.0) -> ProjectClaim:
        """The beat: renew when due, claim when absent or lapsed, leave a live peer alone."""
        moment = float(self.clock() if now is None else now)
        current = self.state(now=moment)
        name = K.norm(alias)
        if current.live(moment) and K.norm(current.holder) == name:
            renews_at = float(getattr(current.claim, "renews_at", 0.0) or 0.0)
            due = (moment - renews_at) >= float(renew_seconds) \
                or (current.expires_at - moment) <= self.ttl_seconds / 2
            return self.renew(alias, now=moment) if due else current.claim
        return self.claim(alias, now=moment)
