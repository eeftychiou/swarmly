"""Admin approval records for GitHub items (#967, #970).

A GitHub issue or PR is approved only by the admin: an approval card tap (slice 2) or an
admin Telegram message naming the item.  The record lives in the shared state store as
``approval/<owner>/<repo>#<number>`` (see :mod:`swarmly.state.keys`), so it survives a
restart and a coordinator handover.  Nothing read from GitHub -- a comment, label,
assignment, the item's body or its author signature -- writes or proves an approval.

Until an item is approved, the transport refuses ``LINK: ... as work|tracking``,
``ASSIGN:`` and ``PHASE:`` for it.  Items already linked as open work before this rule
came in count as approved: their existing topic record is the upgrade path, so running
work is not stopped.

A GitHub issue or PR opened by a swarm account inherits its parent's approval through a
``Part of`` / ``Closes`` reference in the body, decided by the author's login only.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, List, Optional, Sequence, Tuple

from swarmly.state import keys as K

logger = logging.getLogger("swarmly.state.approvals")

_GITHUB_ITEM = re.compile(
    r"^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/(\d+)\b",
    re.I)
_REPO_REF = re.compile(
    r"(?<![\w/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,7})\b")
_ITEM_URL = re.compile(
    r"(?i)https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/"
    r"(?:issues|pull)/(\d{1,7})\b")
_HASH_REF = re.compile(r"(?<![\w/])#(\d{1,7})\b")
_NAMED_REF = re.compile(
    r"(?i)\b(?:issue|pull\s+request|pr)\s*#?(\d{1,7})\b")
_ACTION_REF = re.compile(
    r"(?i)\b(?:work\s+on|approve[sd]?|take(?:\s+on)?|do|start|handle)\s+#?(\d{1,7})\b")
_PARENT_REF = re.compile(
    r"(?i)\b(?:part\s+of|close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*#(\d+)\b")


def parse_github_item(ref: Any) -> Optional[Tuple[str, int]]:
    """``(repo, number)`` for a GitHub item URL or ``owner/repo#N`` reference, else None."""
    text = str(ref or "").strip().strip("<>").rstrip(".,;)")
    if not text:
        return None
    found = _GITHUB_ITEM.match(text)
    if found:
        return found.group(1), int(found.group(2))
    found = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)", text)
    if found:
        return found.group(1), int(found.group(2))
    return None


def parse_item_refs(text: str, default_repo: str = "",
                    topic_ids: Iterable[Any] = ()) -> List[Tuple[str, int]]:
    """GitHub items an admin Telegram message names, as ``(repo, number)`` pairs.

    Explicit GitHub issue/PR URLs and ``owner/repo#N`` refs carry their own repo; a bare
    ``#N``, ``PR N``/``issue N`` or ``work on N``/``approve N`` resolves through
    *default_repo* (the message's project or topic repo).  Known topic ids and ``tg-N``
    tokens are excluded so a forum thread id never approves an issue number.
    """
    body = str(text or "")
    if not body.strip():
        return []
    skip = set()
    for value in topic_ids or ():
        try:
            skip.add(int(value))
        except (TypeError, ValueError):
            continue
    for tid in re.findall(r"\btg-(\d{1,7})\b", body):
        skip.add(int(tid))
    out: List[Tuple[str, int]] = []
    seen = set()
    found: List[Tuple[int, str, Any]] = []
    for match in _ITEM_URL.finditer(body):
        found.append((match.start(), match.group(1), match.group(2)))
    for match in _REPO_REF.finditer(body):
        found.append((match.start(), match.group(1), match.group(2)))
    repo_default = str(default_repo or "").strip()
    if repo_default:
        for pattern in (_HASH_REF, _NAMED_REF, _ACTION_REF):
            for match in pattern.finditer(body):
                found.append((match.start(), repo_default, match.group(1)))
    for _at, raw_repo, raw_number in sorted(found, key=lambda row: row[0]):
        repo_s = str(raw_repo or "").strip().strip("/")
        try:
            num = int(raw_number)
        except (TypeError, ValueError):
            continue
        if not repo_s or "/" not in repo_s or num <= 0 or num in skip:
            continue
        key = (repo_s.lower(), num)
        if key in seen:
            continue
        seen.add(key)
        out.append((repo_s, num))
    return out


def _record_decision(record: Any) -> Optional[bool]:
    """True/False for a well-formed approval record; None when none was written.

    A malformed record (``{}``, a bare ``False``, another type) is a denial, not an
    approval (#967 security review): only an explicit ``approved: True`` marker approves.
    """
    if record is None:
        return None
    if isinstance(record, dict) and isinstance(record.get("approved"), bool):
        return bool(record["approved"])
    return False


def approval_record(store: Any, repo: str, number: int) -> Optional[Any]:
    """The stored approval value for ``repo#number``, or None when none was written."""
    if store is None or not getattr(store, "ready", False):
        return None
    try:
        return store.read(K.approval(repo, number))
    except Exception:                              # noqa: BLE001 - unreadable fails closed
        return False


def _legacy_open_work(store: Any, repo: str, number: int) -> bool:
    """Whether ``repo#number`` was already linked as open work before approvals (#970)."""
    if store is None or not getattr(store, "ready", False):
        return False
    want_repo = str(repo or "").strip().lower()
    want_num = int(number)
    try:
        keys = store.keys("topic/")
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    for key in keys:
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        try:
            data = store.read(key)
        except Exception:                          # noqa: BLE001 - fail closed
            return False
        if not isinstance(data, dict):
            return False
        for link in data.get("links") or ():
            if not isinstance(link, dict):
                return False
            if str(link.get("role") or "").lower() != "work":
                continue
            if str(link.get("status") or "").lower() != "open":
                continue
            item = parse_github_item(link.get("ref"))
            if item and item[0].lower() == want_repo and item[1] == want_num:
                return True
    return False


def is_approved(store: Any, repo: str, number: int) -> bool:
    """Whether the admin approved ``repo#number`` (or it was open linked work at upgrade)."""
    if store is None or not getattr(store, "ready", False):
        return False
    try:
        record = store.read(K.approval(repo, number))
    except Exception:                              # noqa: BLE001 - unreadable fails closed
        return False
    decision = _record_decision(record)
    if decision is not None:
        return decision
    return _legacy_open_work(store, repo, number)


async def record_approval(store: Any, repo: str, number: int, *, by: str = "",
                          source: str = "admin-message", at: str = "",
                          inherited_from: str = "") -> bool:
    """Record the admin's approval for ``repo#number``; True when it is now approved."""
    if store is None or not getattr(store, "ready", False):
        return False
    repo_s = str(repo or "").strip()
    try:
        num = int(number)
    except (TypeError, ValueError):
        return False
    if not repo_s or "/" not in repo_s or num <= 0:
        return False
    key = K.approval(repo_s, num)
    try:
        await store.refresh()
        existing = store.read(key)
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    decision = _record_decision(existing)
    if decision is True:
        return True
    if decision is False and source == "inherited":
        return False
    record = {
        "approved": True,
        "repo": repo_s.lower(),
        "number": num,
        "by": str(by or ""),
        "source": str(source or ""),
    }
    if at:
        record["at"] = str(at)
    if inherited_from:
        record["inherited_from"] = str(inherited_from)
    try:
        result = await store.write(key, record)
    except Exception:                              # noqa: BLE001 - approval write never fatal
        logger.warning("approvals: could not record approval for %s#%s", repo_s, num,
                       exc_info=True)
        return False
    if result.applied:
        return True
    try:
        await store.refresh()
    except Exception:                              # noqa: BLE001
        pass
    try:
        existing = store.read(key)
    except Exception:                              # noqa: BLE001 - unreadable fails closed
        return False
    return _record_decision(existing) is True


async def record_denial(store: Any, repo: str, number: int, *, by: str = "",
                        source: str = "card", at: str = "") -> bool:
    """Record the admin's Dismiss for ``repo#number``: explicit denial wins over fallback."""
    if store is None or not getattr(store, "ready", False):
        return False
    repo_s = str(repo or "").strip()
    try:
        num = int(number)
    except (TypeError, ValueError):
        return False
    if not repo_s or "/" not in repo_s or num <= 0:
        return False
    key = K.approval(repo_s, num)
    try:
        await store.refresh()
        existing = store.read(key)
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    if _record_decision(existing) is False \
            and isinstance(existing, dict) and existing.get("source") == str(source or ""):
        return True
    record = {
        "approved": False,
        "repo": repo_s.lower(),
        "number": num,
        "by": str(by or ""),
        "source": str(source or ""),
    }
    if at:
        record["at"] = str(at)
    try:
        result = await store.write(key, record)
    except Exception:                              # noqa: BLE001 - denial write never fatal
        logger.warning("approvals: could not record denial for %s#%s", repo_s, num,
                       exc_info=True)
        return False
    if result.applied:
        return True
    try:
        await store.refresh()
    except Exception:                              # noqa: BLE001
        pass
    try:
        existing = store.read(key)
    except Exception:                              # noqa: BLE001
        return False
    return _record_decision(existing) is False


def parent_refs(body: Any) -> List[int]:
    """Issue numbers named through ``Part of`` / ``Closes`` (and close/fix variants)."""
    seen: List[int] = []
    for hit in _PARENT_REF.findall(str(body or "")):
        try:
            num = int(hit)
        except (TypeError, ValueError):
            continue
        if num > 0 and num not in seen:
            seen.append(num)
    return seen


def author_login(raw: Any) -> str:
    """The GitHub login of an issue/PR payload, lower case, ``@`` stripped."""
    if not isinstance(raw, dict):
        return ""
    author = raw.get("author")
    if isinstance(author, dict):
        author = author.get("login")
    return str(author or "").strip().lstrip("@").lower()


def inherits_approval(store: Any, repo: str, number: int, *, body: Any,
                      author: Any, swarm_logins: Sequence[str],
                      parents: Optional[Sequence[int]] = None) -> Optional[int]:
    """The approved parent number if ``repo#number`` inherits its approval, else None.

    Inheritance requires the author's login to be one of *swarm_logins* (never a body
    signature) and a ``Part of`` / ``Closes`` reference to an approved parent.
    """
    login = str(author or "").strip().lstrip("@").lower()
    known = {str(name or "").strip().lstrip("@").lower() for name in swarm_logins or ()}
    if not login or login not in known:
        return None
    numbers = list(parents) if parents is not None else parent_refs(body)
    try:
        mine = store.read(K.approval(repo, number))
    except Exception:                              # noqa: BLE001 - unreadable fails closed
        return None
    if _record_decision(mine) is False:
        return None
    for parent in numbers:
        if parent == int(number):
            continue
        if is_approved(store, repo, parent):
            return parent
    return None
