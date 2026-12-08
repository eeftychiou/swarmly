"""Deciding who to wake, and with what news (round 5.5, issue #163).

Item 3 built the rows: facts open and close them. This is item 4's first half -- **the
decision** -- and it is deliberately a pure function over rows, so the round-5 replays can be
frozen as facts in a test instead of replayed by hand.

Four rules, all from the issue:

* **No change, no turn.** A row wakes nobody until the value observed for it differs from the
  value that last woke someone about it (:attr:`Row.woken`). The standing `gh issue view 120`
  check that cost round 5 half a day is exactly the case this removes: an unchanged issue is
  an unchanged observation.
* **The wake names the delta.** ``CI on #146 went from pending to green at c166987``, not
  "check again": the text carries what changed, so the turn can act without re-reading the
  world first.
* **A wake needs news.** The same bot, the same row, the same observation twice is not news;
  the next step goes to the admin instead (:class:`Wake.escalated`), and only once.
* **A claim that contradicts the facts is flagged, not believed.** A bot saying "pushed the
  fix" while the head did not move gets one short notice and the row stays open -- there is no
  path here that closes a row from a bot's word.

Two things this half learned the hard way (#163 review):

* **A wake needs a bot behind it.** ``CI`` owes a result and ``admin`` owes an answer; neither
  has a turn to start, so a row they hold is *observed* and never woken. The transport passes
  its roster (*bots*) and anything off it is treated the same way.
* **An ignored wake has to be able to escalate.** Counting only the wakes that carried news
  made the escalation unreachable: once the news was spent the row went quiet forever and the
  stall this item exists to catch stayed silent. So a wake is given :data:`WAKE_GRACE`, and
  after that the *same* observation earns one nudge, then the admin. A row that was seeded
  with a value and never woken (``wakes == 0``) still says nothing -- that is the standing
  check, not an ignored wake.

Waking the bot -- resolving the row's discussion to a chat and thread, holding the wake while
that topic is busy (#160), and the per-round budget (#164) -- is the other half, and it lives
in the transport.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from swarmly.telegram.owed import ADMIN, CI, Row

#: How many times a row may wake its debtor before a repeat goes to the admin. The rule is
#: "a wake needs news", and after this many wakes the news is owed by someone else.
MAX_WAKES = 2

#: Flags that park a row: it stays open and listed in ``/owed`` but never wakes anyone. Other
#: flags (the #164 "no next actor" note) are information for a reader and still wake.
PARKED_FLAGS = ("exhausted", "unreachable")

#: Hard wake cap across a row's entire lifetime (never reset by adoption or news).
MAX_LIFETIME_WAKES = 3

#: How long a wake is given before the same observation counts as ignored: ten minutes, five
#: beats at the default heartbeat, which is longer than the turn it started usually takes.
WAKE_GRACE = 600.0

#: How many turns one tick may start. A table can hold a dozen changed rows at once (a merge
#: that closes several, a new head that opens three), and waking every debtor in one pass is
#: the burst #164 exists to bound; until that item lands, one tick stays small.
MAX_WAKES_PER_TICK = 2

#: The shortest head we will match by prefix: a four-character fragment matches too much to
#: call "the same commit".
MIN_HEAD = 7


@dataclass(frozen=True)
class Wake:
    """One turn to start: who, where, and the news that is worth it."""

    row: str                    # the row's id
    debtor: str                 # the bot to wake, or ``admin``
    topic: str                  # where the turn goes: the row's discussion, or the admin's
    text: str                   # the delta, in one line
    escalated: bool = False     # this one goes to the admin, not to the debtor
    adopted: bool = False       # taken over from a frozen/former coordinator (#548)


def _short(head: object) -> str:
    """A head the way a human says it: lower case, and the short form when it is a full one."""
    text = str(head or "").strip().lower()
    return text[:MIN_HEAD] if len(text) >= MIN_HEAD else text


def same_head(one: object, two: object) -> bool:
    """Whether two heads name the same commit: equal, or one the short form of the other.

    Bots announce seven-character SHAs while ``gh`` and git answer with forty, so comparing the
    strings as they came made every correct claim a contradiction (#163 review).
    """
    left = str(one or "").strip().lower()
    right = str(two or "").strip().lower()
    if not left or not right:
        return False
    if left == right:
        return True
    if len(left) >= MIN_HEAD and right.startswith(left):
        return True
    return len(right) >= MIN_HEAD and left.startswith(right)


def _addressable(debtor: object, bots: Optional[Iterable[str]]) -> bool:
    """Whether a wake has a bot behind it: a debtor some chat handler can start a turn for."""
    name = str(debtor or "").strip().lstrip("@")
    if not name or name.lower() in (CI.lower(), ADMIN.lower()):
        return False
    if bots is None:
        return True                     # no roster given: any named bot is assumed real
    known = {str(bot or "").strip().lstrip("@").lower() for bot in bots}
    return bool(known) and name.lower() in known


def _where(row: Row) -> str:
    """What the row is about, once: ``a result on c166987 on #146``, head only if it is new.

    The head is added only when ``owes`` does not already name it: a ``ci`` row owes "a result
    on c166987", and saying that twice reads as a bug rather than as a fact (#163 review).
    """
    where = f"{row.owes} on {row.subject}"
    head = str(row.head or "").strip()
    if head and _short(head) not in where.lower():
        where += f" at {head}"
    return where


def delta(row: Row) -> str:
    """One line saying what changed: the row, and the value before and after."""
    return f"{_where(row)}: {row.woken or 'unknown'} to {row.observed or 'unknown'}"


def _repeat(row: Row, moment: float, admin_topic: str) -> Optional[Wake]:
    """The wake an unchanged row still earns: one nudge after the grace, then the admin."""
    if row.wakes <= 0:
        return None                     # seeded, never woken: nothing has been ignored
    if row.woken_at and moment - float(row.woken_at) < WAKE_GRACE:
        return None                     # the turn that woke it is probably still running
    if row.wakes >= MAX_WAKES:
        if row.escalated:
            return None                 # said once, not every beat
        return Wake(row=row.id, debtor=ADMIN, topic=admin_topic,
                    text=(f"{row.debtor} has not acted on {row.owes} on {row.subject} after "
                          f"{row.wakes} wake-ups, and nothing changed since"),
                    escalated=True)
    return Wake(row=row.id, debtor=row.debtor, topic=row.topic,
                text=(f"{_where(row)} -- still {row.observed or 'owed'}, nothing has changed "
                      f"since the last wake ({row.wakes} of {MAX_WAKES})"))


def _adopted_text(row: Row) -> str:
    """The line for a row a new coordinator takes over: what is owed, and from whom."""
    return f"{_where(row)} -- taken over from {row.debtor or 'the former coordinator'}"


def plan(rows: Iterable[Row], *, now: Optional[float] = None,
         bots: Optional[Iterable[str]] = None, admin_topic: str = "",
         adopt: Optional[Callable[[Row], bool]] = None,
         adopt_now: bool = False,
         adopt_ids: Optional[Iterable[str]] = None,
         max_lifetime_wakes: int = MAX_LIFETIME_WAKES,
         repo_of: Optional[Callable[[Row], str]] = None) -> List[Wake]:
    """The wakes this table earns right now -- none when nothing changed.

    A row wakes its debtor when the value observed for it differs from the value that last
    woke anyone. A wake nobody acted on is nudged once after :data:`WAKE_GRACE`, and after
    :data:`MAX_WAKES` wakes with no news the row escalates to the admin instead, once: after
    that the table stops asking, because a debt nobody acts on is the admin's to see, not a
    bot's to be nagged about. An escalation goes to *admin_topic* -- the transport passes the
    place the admin is spoken to, never the row's own discussion (#163 review).

    *adopt* marks the rows a new coordinator has taken over from a frozen or former one
    (#548). Those rows owe no delta: a ``handoff``/``progress``/``merge`` row has no observed
    value at all, and one the former coordinator already woke must still reach its successor.
    *adopt_now* is the takeover's first tick: every adoptable row wakes at once, and its wake
    count starts again, because the debt has a new debtor. *adopt_ids* limits that forcing to
    the rows a previous tick planned but could not start (a busy topic, the per-tick cap), so
    they keep their turn instead of waiting out the grace. Later ticks use the ordinary
    grace-then-admin ladder, so adoption does not become a wake on every beat.
    """
    moment = time.time() if now is None else float(now)
    forced_ids = set(adopt_ids) if adopt_ids is not None else None
    row_list = sorted(rows, key=lambda item: item.id)
    newest_head: Dict[Tuple[str, str, str], Tuple[Tuple[float, float, int], str]] = {}
    for idx, row in enumerate(row_list):
        if not row.is_open:
            continue
        item_key = str(row.item or "").strip().lstrip("#").lower()
        head = str(row.head or "").strip().lower()
        if not item_key or not head:
            continue
        repo = str(repo_of(row) if repo_of is not None else "").strip().lower()
        group = (repo, item_key, row.kind)
        stamp = (float(row.created_at or 0.0), float(row.updated_at or 0.0), idx)
        prev = newest_head.get(group)
        if prev is None or stamp > prev[0]:
            newest_head[group] = (stamp, head)
    wakes: List[Wake] = []
    for row in row_list:
        if not row.is_open or row.flag in PARKED_FLAGS:
            continue
        if max_lifetime_wakes > 0 and int(getattr(row, "lifetime_wakes", 0) or 0) >= max_lifetime_wakes:
            continue
        if not _addressable(row.debtor, bots):
            continue                       # CI, the admin, or nobody this swarm can wake
        item_key = str(row.item or "").strip().lstrip("#").lower()
        head = str(row.head or "").strip().lower()
        if item_key and head:
            repo = str(repo_of(row) if repo_of is not None else "").strip().lower()
            best = newest_head.get((repo, item_key, row.kind))
            if best is not None and not same_head(head, best[1]):
                continue
        observed = str(row.observed or "").strip()
        woken = str(row.woken or "").strip()
        if row.kind == "self" and observed == woken:
            continue                    # a plan step is claimed once; failures do not loop
        if adopt is not None and adopt(row):
            forced = adopt_now and (forced_ids is None or row.id in forced_ids)
            if forced or int(row.wakes) <= 0:
                wakes.append(Wake(row=row.id, debtor=row.debtor, topic=row.topic,
                                  text=_adopted_text(row), adopted=True))
            else:
                repeat = _repeat(row, moment, admin_topic)
                if repeat is not None:
                    wakes.append(repeat)
            continue
        if not observed:
            continue                       # nothing observed yet: no news either way
        if observed == woken:
            repeat = _repeat(row, moment, admin_topic)
            if repeat is not None:
                wakes.append(repeat)
            continue                       # no news: no turn, unless the last one was ignored
        wakes.append(Wake(row=row.id, debtor=row.debtor, topic=row.topic, text=delta(row)))
    return wakes


def mark_woken(rows: Sequence[Row], wakes: Sequence[Wake], *, now: Optional[float] = None,
               max_lifetime_wakes: int = MAX_LIFETIME_WAKES) -> List[Row]:
    """The rows a wake changed, ready to save: its ``woken`` value, count, and time.

    The transport saves what this returns, so a restart cannot wake the same bot about the
    same observation twice -- the wake is a fact, and its record lives with the row. News after
    an escalation starts the count again: that debt is a new one, and it may stall on its own
    (#163 review).
    """
    moment = time.time() if now is None else float(now)
    by_id = {row.id: row for row in rows}
    touched: List[Row] = []
    for wake in wakes:
        row = by_id.get(wake.row)
        if row is None:
            continue
        if wake.escalated:
            row.escalated = True
        else:
            observed = str(row.observed or "").strip()
            if wake.adopted:
                row.wakes = 0              # a new debtor: the old count is not its record
                row.escalated = False
            elif observed != str(row.woken or "").strip():
                row.wakes = 0              # new news: a fresh count, and no stale escalation
                row.escalated = False
            row.woken = observed
            row.wakes = int(row.wakes) + 1
            row.lifetime_wakes = int(getattr(row, "lifetime_wakes", 0) or 0) + 1
            if (max_lifetime_wakes > 0 and row.lifetime_wakes >= max_lifetime_wakes
                    and row.flag not in PARKED_FLAGS):
                row.flag = "exhausted"
            row.woken_at = moment
        row.updated_at = moment
        if row.kind == "self" and not wake.escalated:
            row.state = "closed"
            row.closed_by = "the declared step started"
        touched.append(row)
    return touched


@dataclass(frozen=True)
class Contradiction:
    """A bot's claim that the facts do not support: one notice, and the row stays open."""

    debtor: str
    item: str
    claim: str
    fact: str


def contradictions(claims: Iterable[tuple], *, heads: dict) -> List[Contradiction]:
    """Claims contradicted by the facts, one per claim.

    *claims* are ``(debtor, item, claim, head)`` as the transport saw them in a reply --
    "pushed the fix", "head 38f1977". *heads* maps an item to the head the facts show. A claim
    that names a head the item does not have is a contradiction: the bot believes the head
    moved and it did not, which is the round-5 case of a fix announced but never pushed. The
    two heads are compared through :func:`same_head`, so a short SHA the facts agree with is
    not a contradiction.
    """
    out: List[Contradiction] = []
    for claim in claims or ():
        try:
            debtor, item, said, head = claim
        except (TypeError, ValueError):
            continue
        seen = str((heads or {}).get(str(item), "") or "").strip().lower()
        claimed = str(head or "").strip().lower()
        if not claimed or not seen or same_head(claimed, seen):
            continue
        out.append(Contradiction(debtor=str(debtor), item=str(item), claim=str(said),
                                 fact=f"the head is {_short(seen)}, not {_short(claimed)}"))
    return out


def notice(contradiction: Contradiction) -> str:
    """The one short line a topic gets when a claim and the facts disagree."""
    return (f"{contradiction.debtor} said {contradiction.claim} on {contradiction.item}, but "
            f"{contradiction.fact}. The item stays open: the facts decide, not the claim.")
