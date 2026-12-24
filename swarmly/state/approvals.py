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


_QUOTED_DOUBLE = re.compile(r'"[^"\n]*"|“[^”\n]*”')
_FENCE_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.S)
_REQUEST_VERB = re.compile(
    r"(?i)\b(?:work\s+on|approve[sd]?|fix(?:es|ed)?|handle|take(?:\s+on)?|start|"
    r"implement|investigate|look\s+into|go\s+ahead\s+with|proceed\s+with|pick\s+up|"
    r"tackle|do|assign|claim|own|review)\b")
_BARE_ACTION = re.compile(
    r"(?i)\b(?:work\s+on|approve[sd]?|fix|handle|take(?:\s+on)?|start|implement|"
    r"investigate|look\s+into|go\s+ahead\s+with|proceed\s+with|pick\s+up|tackle|do|"
    r"assign|claim|own|review)\s+#?(\d{1,7})\b")
_NEGATION = re.compile(
    r"(?i)(?:\b(?:not|no|never|skip|skipping|leave|leaving|hold\s+off(?:\s+on)?|avoid|"
    r"without|except|excluding|cancel|revoke|unapprove[sd]?|unapproved|reject(?:ed)?|"
    r"dismiss(?:ed)?|ignore|don't|do\s+not|won't|can't|cannot|shouldn't|wouldn't|isn't|"
    r"aren't|wasn't|weren't|hasn't|haven't|hadn't|didn't|doesn't|nope)\b|\w+n't\b)")
_UNREQUEST = re.compile(
    r"(?i)\b(?:unapprove|un-approve|dismiss|reject(?:ed)?|"
    r"(?:revoke|remove|cancel|withdraw)\s+(?:the\s+)?approval(?:\s+(?:for|of))?)\b")
_BARE_UNAPPROVE = re.compile(
    r"(?i)\b(?:unapprove|un-approve|dismiss|reject(?:ed)?|"
    r"(?:revoke|remove|cancel|withdraw)\s+(?:the\s+)?approval(?:\s+(?:for|of))?)"
    r"\s+#?(\d{1,7})\b")
_QUESTION_START = re.compile(
    r"(?i)^(?:what|how|why|where|who|when|which|whose|is|are|was|were|do|does|did|"
    r"can|could|should|would|will|shall|may|might|has|have|had)\b")
_LIST_HINT = re.compile(r"(?i)\b(?:following|the\s+following|these|below)\b")


def _unquoted(text: Any) -> str:
    """Remove fenced code blocks, blockquote lines and double-quoted spans."""
    body = _FENCE_BLOCK.sub(lambda m: "\n" * m.group(0).count("\n"), str(text or ""))
    lines = []
    for line in body.splitlines():
        if re.match(r"^\s*>", line):
            lines.append("")
        else:
            lines.append(line)
    body = "\n".join(lines)
    return _QUOTED_DOUBLE.sub(lambda m: " " * len(m.group(0)), body)


def _sentences(line: str) -> List[str]:
    """Sentence-sized chunks, without splitting URLs on their dots."""
    parts = re.split(r"(?<=[?!])|(?<=\.)\s+", line)
    return [part.strip() for part in parts if part.strip()]


def _is_question(sentence: str) -> bool:
    text = str(sentence or "").strip()
    if not text:
        return False
    if text.endswith("?"):
        return True
    if _QUESTION_START.match(text):
        # "do work on #500" is an imperative, not a question.
        if not re.match(r"(?i)^do\s+(?:work|fix|approve|handle|take|start|implement|"
                        r"investigate|look|go|proceed|pick|tackle|assign|claim|own|review)\b",
                        text):
            return True
    return False


def _ref_candidates(body: str, default_repo: str = "") -> List[Tuple[int, int, str, int]]:
    """Every item reference in *body* with (start, end, repo, number)."""
    out: List[Tuple[int, int, str, int]] = []
    for match in _ITEM_URL.finditer(body):
        out.append((match.start(), match.end(), match.group(1), int(match.group(2))))
    for match in _REPO_REF.finditer(body):
        out.append((match.start(), match.end(), match.group(1), int(match.group(2))))
    repo_default = str(default_repo or "").strip()
    if repo_default:
        for match in _HASH_REF.finditer(body):
            out.append((match.start(), match.end(), repo_default, int(match.group(1))))
        for match in _NAMED_REF.finditer(body):
            out.append((match.start(), match.end(), repo_default, int(match.group(1))))
        for match in _BARE_ACTION.finditer(body):
            out.append((match.start(1), match.end(1), repo_default,
                        int(match.group(1))))
    return out


def _extract_refs(body: str, default_repo: str = "",
                  topic_ids: Iterable[Any] = (),
                  extra: Optional[List[Tuple[int, int, str, int]]] = None
                  ) -> List[Tuple[str, int]]:
    skip = set()
    for value in topic_ids or ():
        try:
            skip.add(int(value))
        except (TypeError, ValueError):
            continue
    for tid in re.findall(r"\btg-(\d{1,7})\b", body):
        skip.add(int(tid))
    found = _ref_candidates(body, default_repo) + list(extra or [])
    found.sort(key=lambda row: row[0])
    out: List[Tuple[str, int]] = []
    seen = set()
    for _start, _end, raw_repo, num in found:
        repo_s = str(raw_repo or "").strip().strip("/")
        if not repo_s or "/" not in repo_s or num <= 0 or num in skip:
            continue
        key = (repo_s.lower(), num)
        if key in seen:
            continue
        seen.add(key)
        out.append((repo_s, num))
    return out


def extract_item_refs(text: str, default_repo: str = "",
                      topic_ids: Iterable[Any] = ()) -> List[Tuple[str, int]]:
    """Every item reference in *text* without approval-intent filtering (admin commands)."""
    return _extract_refs(text, default_repo, topic_ids)


def _clauses(sentence: str) -> List[Tuple[int, int, str]]:
    """``(start, end, text)`` clause spans split on commas, semicolons and "but"."""
    spans: List[Tuple[int, int, str]] = []
    prev = 0
    for match in re.finditer(r"[,;]|\bbut\b", sentence):
        spans.append((prev, match.start(), sentence[prev:match.start()]))
        prev = match.end()
    spans.append((prev, len(sentence), sentence[prev:]))
    return spans


def _approved_in_sentence(sentence: str, default_repo: str, *,
                          list_mode: bool = False,
                          extra: Optional[List[Tuple[int, int, str, int]]] = None
                          ) -> List[Tuple[str, int]]:
    if _is_question(sentence):
        return []
    refs = sorted(_ref_candidates(sentence, default_repo) + list(extra or []),
                  key=lambda row: row[0])
    if not refs:
        return []
    out: List[Tuple[str, int]] = []
    active: Optional[bool] = None
    for cstart, cend, ctext in _clauses(sentence):
        crefs = [row for row in refs if cstart <= row[0] < cend]
        verbs = [m for m in _REQUEST_VERB.finditer(ctext)
                 if not _UNREQUEST.search(ctext[max(0, m.start() - 12):m.end() + 8])]
        clean = any(not _NEGATION.search(ctext[:m.start()]) for m in verbs)
        if clean:
            active = True
        elif verbs:
            active = False
        elif _NEGATION.search(_UNREQUEST.sub("", ctext)):
            active = False
        elif _UNREQUEST.search(ctext):
            active = False
        elif list_mode and active is None:
            active = True
        if not crefs or active is not True:
            continue
        for start, _end, raw_repo, num in crefs:
            local = ctext[:start - cstart]
            if _NEGATION.search(_UNREQUEST.sub("", local)) \
                    or _UNREQUEST.search(local):
                continue
            out.append((str(raw_repo or "").strip(), int(num)))
    return out


def parse_item_refs(text: str, default_repo: str = "",
                    topic_ids: Iterable[Any] = ()) -> List[Tuple[str, int]]:
    """GitHub items an admin Telegram message clearly requests to work on/approve (#971).

    Only a direct, non-negated, non-question request counts.  Quotes, blockquotes and
    forwarded text are ignored; unclear wording approves nothing.  A list introduced by
    "the following issues:" approves the listed items; "work on #500, not #501" approves
    only #500, and a negation carries across comma-separated continuation items.
    """
    body = _unquoted(text)
    if not body.strip():
        return []
    repo_default = str(default_repo or "").strip()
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

    def add(pairs: Iterable[Tuple[str, int]]) -> None:
        for repo, num in pairs:
            repo_s = str(repo or "").strip().strip("/")
            if not repo_s or "/" not in repo_s or int(num) <= 0 or int(num) in skip:
                continue
            key = (repo_s.lower(), int(num))
            if key in seen:
                continue
            seen.add(key)
            out.append((repo_s, int(num)))

    list_mode = False
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            list_mode = False
            continue
        line_pairs: List[Tuple[str, int]] = []
        for sentence in _sentences(line):
            extra: List[Tuple[int, int, str, int]] = []
            if list_mode and repo_default:
                found = re.match(r"^(?:[-*•]|\d+[.)])?\s*#?(\d{1,7})\b", sentence)
                if found and not _NEGATION.search(sentence[:found.start(1)]):
                    extra.append((found.start(1), found.end(1), repo_default,
                                  int(found.group(1))))
            pairs = _approved_in_sentence(
                sentence, repo_default, list_mode=list_mode, extra=extra)
            add(pairs)
            line_pairs.extend(pairs)
        has_verb = bool(_REQUEST_VERB.search(line)) and not _UNREQUEST.search(line)
        if has_verb and (_LIST_HINT.search(line)
                         or line.rstrip().endswith(":") or ":" in line):
            list_mode = True
        elif list_mode and not re.match(r"^\s*(?:[-*•]|\d+[.)])", line) \
                and not line_pairs and not _HAS_REF_LINE(line):
            list_mode = False
    return out


def _HAS_REF_LINE(line: str) -> bool:
    return bool(_ITEM_URL.search(line) or _REPO_REF.search(line)
                or _HASH_REF.search(line) or _NAMED_REF.search(line))


def _unapproval_in_sentence(sentence: str, default_repo: str, *,
                            extra: Optional[List[Tuple[int, int, str, int]]] = None
                            ) -> List[Tuple[str, int]]:
    if _is_question(sentence) or not _UNREQUEST.search(sentence):
        return []
    refs = sorted(_ref_candidates(sentence, default_repo) + list(extra or []),
                  key=lambda row: row[0])
    out: List[Tuple[str, int]] = []
    active = False
    for cstart, cend, ctext in _clauses(sentence):
        crefs = [row for row in refs if cstart <= row[0] < cend]
        unmatched = list(_UNREQUEST.finditer(ctext))
        clean = any(not _NEGATION.search(ctext[:m.start()]) for m in unmatched)
        if clean:
            active = True
        elif unmatched:
            active = False
        elif _REQUEST_VERB.search(ctext):
            active = False
        elif _NEGATION.search(_UNREQUEST.sub("", ctext)):
            active = False
        if not crefs or not active:
            continue
        for start, _end, raw_repo, num in crefs:
            local = ctext[:start - cstart]
            if _NEGATION.search(_UNREQUEST.sub("", local)):
                continue
            out.append((str(raw_repo or "").strip(), int(num)))
    return out


def parse_unapproval_refs(text: str, default_repo: str = "",
                          topic_ids: Iterable[Any] = ()) -> List[Tuple[str, int]]:
    """Items an admin Telegram message clearly asks to unapprove (#971)."""
    body = _unquoted(text)
    if not body.strip():
        return []
    repo_default = str(default_repo or "").strip()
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
    for raw_line in body.splitlines():
        for sentence in _sentences(raw_line):
            extra: List[Tuple[int, int, str, int]] = []
            if repo_default:
                for found in _BARE_UNAPPROVE.finditer(sentence):
                    extra.append((found.start(1), found.end(1), repo_default,
                                  int(found.group(1))))
            for raw_repo, num in _unapproval_in_sentence(
                    sentence, repo_default, extra=extra):
                repo_s = str(raw_repo or "").strip().strip("/")
                if not repo_s or "/" not in repo_s or int(num) <= 0 \
                        or int(num) in skip:
                    continue
                key = (repo_s.lower(), int(num))
                if key in seen:
                    continue
                seen.add(key)
                out.append((repo_s, int(num)))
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


def _legacy_link_items(store: Any) -> Optional[List[str]]:
    """The open work / tracking links present in the topic records, or None if unreadable."""
    if store is None or not getattr(store, "ready", False):
        return None
    try:
        keys = store.keys("topic/")
    except Exception:                              # noqa: BLE001 - fail closed
        return None
    items: List[str] = []
    seen = set()
    for key in keys:
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        try:
            data = store.read(key)
        except Exception:                          # noqa: BLE001 - fail closed
            return None
        if not isinstance(data, dict):
            return None
        for link in data.get("links") or ():
            if not isinstance(link, dict):
                return None
            role = str(link.get("role") or "").lower()
            if role == "work":
                if str(link.get("status") or "").lower() != "open":
                    continue
            elif role == "tracking":
                latest = None
                for change in data.get("history") or ():
                    if isinstance(change, dict) and change.get("field") == "phase" \
                            and str(change.get("link") or "") == str(link.get("id") or ""):
                        latest = change
                if latest is not None and str(latest.get("to") or "") == "done" \
                        and str(latest.get("by") or "").strip().lower() not in ("", "github"):
                    continue
            else:
                continue
            item = parse_github_item(link.get("ref"))
            if not item:
                continue
            ref = f"{item[0].lower()}#{int(item[1])}"
            if ref not in seen:
                seen.add(ref)
                items.append(ref)
    return items


async def ensure_legacy_approvals(store: Any) -> bool:
    """Snapshot pre-upgrade open work / tracking links once (#970/#971).

    Tracking issues linked before approvals count as approved for their swarm-opened
    children, but links created later must never create an approval.  The snapshot is
    taken once per shared store, so it survives restarts and coordinator handover.
    """
    if store is None or not getattr(store, "ready", False):
        return False
    try:
        await store.refresh()
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    try:
        existing = store.read(K.APPROVAL_LEGACY)
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    if existing is not None:
        return True
    items = _legacy_link_items(store)
    if items is None:
        return False
    try:
        result = await store.write(K.APPROVAL_LEGACY, {"items": items})
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    if result.applied:
        return True
    try:
        await store.refresh()
        return store.read(K.APPROVAL_LEGACY) is not None
    except Exception:                              # noqa: BLE001
        return False


def _legacy_open_work(store: Any, repo: str, number: int) -> bool:
    """Whether ``repo#number`` was already linked as open work/tracking before approvals."""
    if store is None or not getattr(store, "ready", False):
        return False
    want_repo = str(repo or "").strip().lower()
    want_num = int(number)
    want = f"{want_repo}#{want_num}"
    try:
        marker = store.read(K.APPROVAL_LEGACY)
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    if marker is not None:
        if not isinstance(marker, dict) or not isinstance(marker.get("items"), list):
            return False
        return any(str(item).strip().lower() == want for item in marker["items"])
    # Before the first snapshot (old tests / pre-upgrade reads): existing open work and
    # tracking links count; once the snapshot exists only its items do (#971 point 3).
    items = _legacy_link_items(store)
    if items is None:
        return False
    return want in items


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
