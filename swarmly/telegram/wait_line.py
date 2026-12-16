"""``WAIT``: a reply says what it waits on, and the transport turns it into a row (#165).

Round 5.5 item 6 is the migration: the model stops arming timers and running standing checks,
and says what it is waiting for instead. That line is the whole interface --

    WAIT review #133 head 38f1977 from Reasonix
    WAIT ci #173 head 9fb2f21
    WAIT merge #173 head b40f3ae from Claudebot
    WAIT progress #166 from Antigravity
    WAIT answer on the Drive credentials from admin

-- and everything else is the transport's: the row is opened (``owed.Row``), the deadline and
the ladder come from #164's guard, and the wake comes from #163's ``owed_wake``. Nothing here
runs a check, reads a clock into a timer, or trusts a model about a commit: a head is a sha or
the line is refused.

**A refused line is still removed from the reply** and said back into it, the way a refused
``WAKE`` is: a promise the bot thinks it made is worse than a line that never appeared.
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

from swarmly.telegram.owed import ADMIN, CI, OwedError, Row

#: The marker, at the start of a line (case-insensitive), like ``WAKE``.
WAIT_MARKER = "WAIT"

#: What a bot may wait on. Each maps to the row kind that models it: a verdict is owed by a
#: bot on a head, CI by the transport, a merge by the coordinator, progress by an owner, and an
#: answer by the admin.
KINDS = {
    "review": "verdict",
    "qa": "verdict",
    "ci": "ci",
    "merge": "merge",
    "progress": "progress",
    "handoff": "handoff",
    "answer": "admin",
    "admin": "admin",
}

#: The kinds whose row is bound to one head: a verdict or a result on older code is not one.
HEAD_BOUND_KINDS = ("review", "qa", "ci", "merge")


class WaitError(ValueError):
    """A line that cannot become a row: said back to the bot, never silently dropped."""


class DebtorCannotAct(WaitError):
    """A ``WAIT`` naming a debtor that cannot act now. Carries who and why, so the transport
    can bounce the refusal to the sender without parsing the sentence (#247 review)."""

    def __init__(self, debtor: str, why: str) -> None:
        super().__init__(f"{debtor} is {why}: name a peer who can act")
        self.debtor = debtor
        self.why = why


def _words(line: str) -> List[str]:
    return str(line or "").strip().split()


def _head(words: Sequence[str]) -> str:
    """The ``head <sha>`` token, or "" when the line names none."""
    for index, word in enumerate(words):
        if word.lower() == "head" and index + 1 < len(words):
            return words[index + 1]
    return ""


def _check(words: Sequence[str]) -> str:
    """The ``check <name>`` token on a ``WAIT ci`` line, or "" when it names none."""
    for index, word in enumerate(words):
        if word.lower() == "check" and index + 1 < len(words):
            return words[index + 1].strip().strip("\"'")
    return ""


def _from(words: Sequence[str]) -> str:
    """The ``from <alias>`` token, or "" when the line names none."""
    for index, word in enumerate(words):
        if word.lower() == "from" and index + 1 < len(words):
            return words[index + 1].lstrip("@")
    return ""


#: ``owner/name#N`` (or ``#owner/name#N``): an item that names its own repo (#520).
_REPO_ITEM = re.compile(r"^#?([\w.-]+/[\w.-]+)#(\d+)[.,;:]?$")


def _item(words: Sequence[str]) -> str:
    """The first ``#N``/``owner/repo#N`` token, as rows write it (``#173``)."""
    for word in words:
        found = _REPO_ITEM.match(word)
        if found:
            return "#" + found.group(2)
        if word.startswith("#"):
            return "#" + word.lstrip("#").split("#")[-1]
    return ""


def _item_repo(words: Sequence[str]) -> str:
    """The repo an ``owner/name#N`` item names, or "" for a bare ``#N``."""
    for word in words:
        found = _REPO_ITEM.match(word)
        if found:
            return found.group(1)
        if word.startswith("#"):
            return ""
    return ""


#: Where a row's repo is written: ``opened_by`` ends with it, and the owed check reads it back.
REPO_TAG = " repo="


def row_repo(row: Any) -> str:
    """The repo a row's ``opened_by`` records (``… repo=owner/name``), or ""."""
    said = str(getattr(row, "opened_by", "") or "")
    at = said.rfind(REPO_TAG)
    return said[at + len(REPO_TAG):].split()[0].strip() if at >= 0 else ""


def _owes(kind: str, words: Sequence[str], head: str, item: str) -> str:
    """What the row says is owed, in the bot's own words when it gave any."""
    said = " ".join(word for word in words[2:]
                    if word.lower() not in ("head", "from") and word not in (head, _from(words))
                    and not word.startswith("#") and not _REPO_ITEM.match(word))
    said = said.strip(" ,.;:")
    if said and said.lower() not in ("on", "at"):
        return said if said.lower().startswith(("on ", "at ")) else f"on {said}"
    return {
        "review": "a review verdict", "qa": "a QA verdict", "ci": "a result",
        "merge": "a merge", "progress": "progress", "handoff": "an answer",
        "answer": "an answer", "admin": "an answer",
    }.get(kind, "something")


def _question_key(owes: str) -> str:
    """The question, keyed the way ``owed.admin_row`` keys it: two questions, two debts.

    A row's id is ``<kind>:<item>[@<head>][@<key_extra>]:<debtor>``, and an admin row usually
    has no item -- so without a key two questions to the admin in one topic write the same id
    and the second is never owed (#209 review). The question is what differs, so it is what
    keys the row; the same question asked again updates the one row.
    """
    return hashlib.sha1(owes.encode("utf-8")).hexdigest()[:7]


def parse_line(line: str, *, topic: str = "", place: str = "",
               at: Optional[float] = None,
               unable: Optional[Mapping[str, str]] = None,
               repo: str = "", repos: Sequence[str] = (),
               disabled_repos: Sequence[str] = ()) -> Row:
    """One ``WAIT`` line as a row. Raises :class:`WaitError` with the reason it cannot be one.

    *unable* maps a bot's alias (lower case) to why it cannot act -- paused, frozen, out of
    quota, down. A row owed by such a bot is a row nothing will deliver, so the line is refused
    with one line and the peer is named as the reason (#246): the transport accepted
    ``WAIT … from Antigravity`` while Antigravity's own pulse said ``paused``, and the round
    then waited on a bot that was never going to answer.

    *repo* is the repo a bare ``#N`` means where the line was written ("" when that cannot be
    told), and *repos* every repo this bot's projects name. The row records its repo, so the
    check that closes rows for merged PRs knows where to look. With several repos and none
    told, a bare ``#N`` is refused: a row nothing can place is a row nothing can close, and
    its reminders went on for good (#520).
    """
    moment = time.time() if at is None else float(at)
    words = _words(line)
    if not words or words[0].upper() != WAIT_MARKER:
        raise WaitError("not a WAIT line")
    if len(words) < 2:
        raise WaitError("WAIT needs a kind: WAIT review #133 head 38f1977 from Reasonix")
    kind = words[1].strip().lower()
    if kind not in KINDS:
        raise WaitError(f"WAIT does not know {kind!r}: use one of "
                        f"{', '.join(sorted(KINDS))}")
    head = _head(words)
    debtor = _from(words)
    item = _item(words)
    if kind in HEAD_BOUND_KINDS and not head:
        raise WaitError(f"WAIT {kind} needs the head it is about: WAIT {kind} "
                        f"{item or '#N'} head <sha>")
    if KINDS[kind] in ("verdict", "merge", "progress", "handoff") and not debtor:
        raise WaitError(f"WAIT {kind} needs the bot that owes it: WAIT {kind} "
                        f"{item or '#N'} from <alias>")
    if KINDS[kind] == "ci" and debtor:
        raise WaitError("WAIT ci is owed by the transport, not a bot: drop "
                        f"'from {debtor}'")
    cannot = str((unable or {}).get(str(debtor or "").strip().lower(), "") or "").strip()
    if debtor and cannot:
        raise DebtorCannotAct(debtor.lstrip("@"), cannot)
    named = _item_repo(words)
    disabled_lower = {str(r).lower() for r in disabled_repos}
    if named and named.lower() in disabled_lower:
        raise WaitError(f"{named} is not a repo this swarm works in (project is disabled)")
    if item and not named and repo and repo.lower() in disabled_lower:
        raise WaitError(f"{repo} is not a repo this swarm works in (project is disabled)")
    if named and repos and named.lower() not in {str(r).lower() for r in repos}:
        raise WaitError(f"{named} is not a repo this swarm works in: "
                        f"use one of {', '.join(sorted(repos))}")
    where = named or repo or (repos[0] if len(repos) == 1 else "")
    if item and not where and len(repos) > 1:
        raise WaitError(f"{item} names no repository here, and this swarm works in "
                        f"{len(repos)}: write it as owner/name{item}, e.g. "
                        f"WAIT {kind} {sorted(repos)[0]}{item} …")
    row_kind = KINDS[kind]
    check = ""
    if row_kind == "ci":
        check = _check(words)
        if any(word.lower() == "check" for word in words) and not check:
            raise WaitError("WAIT ci check needs the check's name: check py3.11")
        if check and (" " in check or len(check) > 40):
            raise WaitError("WAIT ci check takes one short name: check py3.11")
    owes = f"a result on {check}" if check else _owes(kind, words, head, item)
    if row_kind == "handoff":
        extra = place
    elif row_kind == "admin":
        extra = f"{topic or '-'}#q{_question_key(owes)}"
    else:
        extra = ""
    try:
        return Row(kind=row_kind, item=item, debtor=debtor or (CI if row_kind == "ci" else ADMIN),
                   # "a review on <the bot's words>"; the default already says "a review
                   # verdict", so prefixing it again read "a review a review verdict" (25 Oct).
                   owes=f"a {kind} {owes}" if kind in ("review", "qa")
                   and owes.lower().startswith(("on ", "at ")) else owes,
                   head=head, check=check, topic=topic, key_extra=extra,
                   opened_by=f"WAIT line in {topic or 'a discussion'}"
                   + (f"{REPO_TAG}{where}" if item and where else ""),
                   created_at=moment, updated_at=moment)
    except OwedError as exc:
        raise WaitError(str(exc)) from exc


def from_wake(spec: Any, *, alias: str, topic: str = "", at: Optional[float] = None) -> Row:
    """A retired ``WAKE`` line as the row that replaces it (#165).

    ``WAKE in=10m check="gh pr checks 209" then="merge it"`` was a promise to *look again* at
    something in ten minutes. The step the migration removes is the timer, not the promise, so
    the promise becomes a row: the bot owes itself progress on the item the check named, with
    the check and the action written down, and the guard's ladder (#164) and the wakes (#163)
    act on it. A check that names no item (``git status``) is progress with no item.

    The check is part of the row's key: two checks on one PR are two promises, and re-arming
    the same check updates the row instead of opening a second one -- which is what the old
    "one standing check per PR or issue" rule did by replacing the timer.
    """
    moment = time.time() if at is None else float(at)
    from swarmly.telegram.wake import subject_of

    argv = tuple(getattr(spec, "argv", ()) or ())
    check = " ".join(argv) or str(getattr(spec, "check", "") or "").strip()
    subject = subject_of(argv) if argv else None
    kind, number, repo = subject if subject else ("", "", "")
    item = f"#{number}" if number else ""
    then = str(getattr(spec, "then", "") or "").strip()
    in_seconds = float(getattr(spec, "in_seconds", 0.0) or 0.0)
    where = f" in {repo}" if repo else ""
    opened = (f"a WAKE line that checked `{check}`{where}"
              + (f" then \"{then[:100]}\"" if then else ""))
    # `in=` is the row's own deadline. It is always there -- the WAKE parser requires it -- so
    # there is no "row nothing can act on" branch to flag: a line without `in=` never gets this
    # far, and one with it is acted on by the guard's ladder even when that clock is off
    # (#213 review).
    return Row(kind="progress", item=item, debtor=str(alias or "").strip(),
               owes=f"a look at `{check}`{where}",
               key_extra=f"wake#{_question_key(check)}", topic=topic,
               opened_by=opened[:200], deadline=moment + in_seconds,
               created_at=moment, updated_at=moment)


def extract_waits(text: str, *, topic: str = "", place: str = "",
                  at: Optional[float] = None,
                  unable: Optional[Mapping[str, str]] = None,
                  cannot_act: Optional[List[Tuple[str, str]]] = None,
                  repo: str = "", repos: Sequence[str] = (),
                  disabled_repos: Sequence[str] = (),
                  ) -> Tuple[str, List[Row], List[str]]:
    """``(text, rows, reasons)``: every ``WAIT`` line turned into a row and removed.

    A line is stripped in every case -- a refused one is said back into the reply instead of
    being posted as prose -- and every refusal comes back in *reasons*.
    """
    if not text or WAIT_MARKER not in text.upper():
        return text, [], []
    rows: List[Row] = []
    reasons: List[str] = []
    kept: List[str] = []
    for line in str(text).splitlines():
        if not line.strip().upper().startswith(WAIT_MARKER):
            kept.append(line)
            continue
        if line.strip().upper() == WAIT_MARKER or not line.strip().upper()[
                len(WAIT_MARKER):].startswith((" ", "\t")):
            kept.append(line)           # "WAITING for the bus" is prose, not a line
            continue
        try:
            rows.append(parse_line(line, topic=topic, place=place, at=at, unable=unable,
                                   repo=repo, repos=repos, disabled_repos=disabled_repos))
        except WaitError as exc:
            reasons.append(str(exc))
            if isinstance(exc, DebtorCannotAct) and cannot_act is not None:
                cannot_act.append((exc.debtor, exc.why))
    return "\n".join(kept).strip(), rows, reasons


def ack(row: Row) -> str:
    """What the bot is told its own line became: one short line, not a paragraph.

    It never starts with ``WAIT <kind>``: the row's kind (``verdict``) is not a word a ``WAIT``
    line accepts, and a bot that copied the ack as its next line was refused (live, 25 Oct).
    """
    said = f"{row.debtor} owes {row.owes}"
    if str(row.subject).lower() not in str(row.owes).lower():
        said += f" for {row.subject}"
    if row.head and row.head not in said:
        said += f" at {row.head}"
    return f"⏳ recorded: {said}"


def line_for(rows: Iterable[Row]) -> List[str]:
    """One ack per row, for a caller that wants them as a list."""
    return [ack(row) for row in rows or ()]
