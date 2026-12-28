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

#1014: a clear admin work request in a topic approves the issues a swarm account files in
that topic's project repo during the turn that answers it (``admin-topic-request``), and a
child with an approved parent is checked at link time (``inherited``).  Neither automatic
source ever overrides an explicit denial.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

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
_BULLET_LINE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_ADDRESS_PREFIX = re.compile(r"^(?:\s*(?:\[[^\]\n]{1,40}\]|@\w+))[:,]?\s*")
_REQUEST_OPENER = re.compile(
    r"(?i)^\s*(?:(?:please\s+)?(?:can\s+you|could\s+you|would\s+you)\s+(?:please\s+)?|"
    r"(?:please\s+)?(?:i\s+want\s+you\s+to|i'd\s+like\s+you\s+to|i\s+need\s+you\s+to|"
    r"let's|lets|go\s+ahead\s+and)\s+|please\s+|you\s+should\s+|just\s+)?"
    r"(?:work\s+on|approve|fix|handle|take(?:\s+on)?|start|implement|investigate|"
    r"look\s+into|go\s+ahead\s+with|proceed\s+with|pick\s+up|tackle|do|assign|claim|own|"
    r"review)\b")

#: Whole-message work-request grammar (#1014): the admin asks for work without naming an
#: issue because the coordinator will file the issues during its answering turn.  Anchored
#: at the start of a sentence, so statements about work ("They will work on ...", "We
#: discussed work on ...") are not requests; questions, negations, quotes and fenced
#: examples are excluded by :func:`is_work_request`.
_WORK_ACTIONS = (
    r"work\s+on|fix|handle|take(?:\s+on)?|start|implement|investigate|look\s+into|"
    r"go\s+ahead\s+with|proceed\s+with|pick\s+up|tackle|create|file|open|build|"
    r"add|write|make|prepare|set\s*up|design|plan|do|approve|assign|claim|"
    r"own|review"
)
_WORK_REQUEST_PREFIX = (
    r"(?:(?:yes|yeah|yep|ok|okay|sure)[\s,!.-]+)?"
    r"(?:(?:please\s+)?(?:can\s+you|could\s+you|would\s+you)\s+(?:please\s+)?|"
    r"(?:please\s+)?(?:i\s+want\s+you\s+to|i'd\s+like\s+you\s+to|i\s+need\s+you\s+to|"
    r"let's|lets|go\s+ahead\s+and)\s+|please\s+|you\s+should\s+|just\s+)?"
)
_WORK_REQUEST_OPENER = re.compile(
    rf"(?i)^\s*(?P<prefix>{_WORK_REQUEST_PREFIX})(?P<action>{_WORK_ACTIONS})\b")
_GO_AHEAD_ONLY = re.compile(
    r"(?i)^(?:yes|yeah|yep|ok|okay|sure)?[,!.\s-]*(?:please\s+)?"
    r"(?:go\s+ahead|proceed|do\s+it)(?:[\s,.]*please)?[\s,.!-]*$")
#: Words that only follow a copula/auxiliary or say what state work is in; after the action
#: phrase they turn the sentence into a statement ("Work on X is in progress", "Design
#: done", "Fix pending", "Build green", "Review complete") rather than an imperative (#1014).
_DECLARATIVE_MARKERS = re.compile(
    r"(?i)\b(?:is|are|was|were|am|be|been|being|"
    r"seems?|looks?|sounds?|feels?|appears?|remains?|becomes?|became|"
    r"has|have|had|does|did|will|would|shall|should|can|could|may|might|must|"
    r"works?|needs?|fails?|succeeds?|runs?|goes?|comes?|means?|makes?|takes?|"
    r"got|gets?|went|came|ran|made|took|gave|saw|said|found|kept|sent|held|built|"
    r"wrote|began|brought|thought|told|happened|knew|grew|drew|chose|spoke|broke|"
    r"fell|felt|lost|met|paid|rose|sat|stood|taught|threw|won|"
    r"ships?|lands?|blocks?|waits?|depends?|happens?|arrives?|launches?|"
    r"expects?|requires?)\b")
_STATUS_WORDS = frozenset({
    "done", "pending", "green", "red", "yellow", "amber", "complete", "completed",
    "approved", "merged", "started", "finished", "failed", "passed", "passing",
    "failing", "ready", "unclear", "clear", "good", "bad", "ok", "okay", "fine",
    "final", "blocked", "open", "closed", "underway", "progress", "waiting",
    "working", "running", "stale", "broken", "fixed", "shipped", "deployed",
    "drafted", "reviewed", "tested", "updated", "overdue",
})
_STATUS_PHRASE = re.compile(
    r"(?i)\b(?:in\s+(?:progress|review|development|testing|qa|flight|production)|"
    r"under\s*way)\b")
_TIME_AFTER_STATUS = frozenset({
    "yesterday", "today", "tomorrow", "tonight", "earlier", "already", "recently",
    "before", "ago", "later", "now", "just", "last", "next",
})
_PREDICATE_PREPOSITIONS = frozenset({
    "by", "with", "for", "in", "on", "at", "to", "into", "since", "until",
})
_RELATIVE_RE = re.compile(
    r"(?i)\b(?:what|which|who|whom|whose|that|where|when|why|how)\b")
_FUSED_RELATIVE = frozenset({"what", "who", "whom", "whose"})
_ACTION_FILLER = frozenset({"please", "kindly", "now", "asap", "soon"})
_PRONOUN_OBJECTS = frozenset({
    "it", "this", "that", "these", "those", "them", "me", "us", "him", "her",
    "what", "who", "whom", "whose",
})
#: A bare single-word action ("Design ...", "Plan ...") without a request prefix is only
#: an imperative when its object is introduced like one (determiner, pronoun, ref, proper
#: noun); otherwise it is commonly a heading or noun phrase ("Design notes", "Plan for X").
_OBJECT_STARTERS = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "it", "them", "me", "us", "him",
    "her", "all", "each", "every", "some", "any", "no", "our", "your", "my", "its",
    "their", "both", "one", "two", "three", "new", "next", "current", "existing",
    "following", "below", "what", "who", "whom", "whose",
})
_COLON_NOT_URL = re.compile(r":(?!//)")
#: A later retraction makes the message unclear, so it approves nothing (#1014).
_RETRACTION = re.compile(
    r"(?i)\b(?:never\s*mind|on\s+second\s+thought|forget\s+it|"
    r"actually\s+(?:don'?t|do\s+not|not)|not\s+yet|hold\s+off)\b")
_TOKEN_RE = re.compile(r"[A-Za-z0-9#/._@'-]+")


def _request_tokens(text: str) -> List[str]:
    out: List[str] = []
    for raw in _TOKEN_RE.findall(text or ""):
        token = raw.strip(".,;:!?()[]{}\"'").lower()
        if token:
            out.append(token)
    return out


def _chunk_is_statement(chunk: str, *, has_prefix: bool) -> bool:
    """Whether a comma/conjunction chunk of a request is really a declarative statement."""
    tokens = [token for token in _request_tokens(chunk)
              if token not in _ACTION_FILLER]
    if not tokens:
        return False
    relative = _RELATIVE_RE.search(chunk)
    if relative is not None:
        marker = relative.group(0).lower()
        before = [token for token in _request_tokens(chunk[:relative.start()])
                  if token not in _ACTION_FILLER]
        after = [token for token in _request_tokens(chunk[relative.end():])
                 if token not in _ACTION_FILLER and token not in _TIME_AFTER_STATUS]
        if not before and marker not in _FUSED_RELATIVE and after:
            return True                        # "Design that is unclear"
        return False                           # a relative clause attached to the object
    if _STATUS_PHRASE.search(chunk) or _DECLARATIVE_MARKERS.search(chunk):
        return True
    if tokens[0] in _STATUS_WORDS and (not has_prefix or len(tokens) == 1):
        return True
    for index, token in enumerate(tokens):
        predicate = token in _STATUS_WORDS or bool(re.fullmatch(r"[a-z]{2,}ed", token))
        if not predicate:
            continue
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if not following or following in _TIME_AFTER_STATUS \
                or following in _PREDICATE_PREPOSITIONS or following.endswith("ly"):
            return True
    return False


def _contains_statement(remainder: str, *, has_prefix: bool) -> bool:
    """Whether any clause after the action phrase reads as a statement, not an object."""
    chunks = re.split(r"[,;]|\band\b|\bbut\b|\bor\b", remainder or "")
    for chunk in chunks:
        if _chunk_is_statement(chunk, has_prefix=has_prefix):
            return True
    return False


def _strip_addresses(text: str) -> str:
    probe = str(text or "")
    while True:
        found = _ADDRESS_PREFIX.match(probe)
        if found is None or found.end() == 0:
            break
        probe = probe[found.end():]
    return probe


def _has_request_opener(text: str) -> Optional[re.Match]:
    """A request verb anchored at the start of a clause (after an address/please)."""
    return _REQUEST_OPENER.match(_strip_addresses(text))


def _has_unapproval_opener(text: str) -> Optional[re.Match]:
    """An unapproval verb anchored at the start of a clause (/unapprove or please unapprove)."""
    probe = _strip_addresses(text).lstrip()
    if probe.startswith("/"):
        probe = probe[1:].lstrip()
    probe = re.sub(r"(?i)^please\s+", "", probe)
    return _UNREQUEST.match(probe)


def _only_refs_remainders(clause: str, refs: Sequence[Tuple[int, int, Any, Any]],
                          offset: int) -> bool:
    """Whether a continuation clause holds only refs and list glue (no prose)."""
    pieces = []
    last = 0
    for start, end, _repo, _num in sorted(refs, key=lambda row: row[0]):
        rel_s, rel_e = start - offset, end - offset
        if rel_s < last:
            continue
        pieces.append(clause[last:rel_s])
        last = max(last, rel_e)
    pieces.append(clause[last:])
    rest = " ".join(pieces)
    rest = re.sub(r"(?i)\b(?:and|or|also|plus|too|then|item|items|issue|issues)\b", " ", rest)
    rest = re.sub(r"[\s,;:.!?()\-–—\[\]]+", "", rest)
    return rest == ""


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
    stripped = _strip_addresses(text)
    if _QUESTION_START.match(stripped):
        # Only a polite request ("can/could/would you work on ...") is not a question; a
        # "Do we/they ..." question stays a question and approves nothing.
        polite = bool(re.match(r"(?i)^(?:please\s+)?(?:can|could|would)\s+you\b",
                               stripped))
        if not (polite and _has_request_opener(text) is not None):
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


def _clauses(sentence: str) -> List[Tuple[int, int, str, str]]:
    """``(start, end, text, sep)`` clause spans split on commas/semicolons/but/and."""
    spans: List[Tuple[int, int, str, str]] = []
    prev = 0
    sep = ""
    for match in re.finditer(r"[,;]|\bbut\b|\band\b", sentence):
        spans.append((prev, match.start(), sentence[prev:match.start()], sep))
        sep = match.group(0).lower()
        prev = match.end()
    spans.append((prev, len(sentence), sentence[prev:], sep))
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
    clauses = _clauses(sentence)
    first_text = clauses[0][2] if clauses else sentence
    first_strip = _strip_addresses(first_text)
    imperative_context = bool(
        _has_request_opener(first_text) is not None
        or _has_unapproval_opener(first_text) is not None
        or re.match(r"(?i)^(?:please\s+)?(?:don't|do\s+not)\b", first_strip))
    out: List[Tuple[str, int]] = []
    active: Optional[bool] = None
    for cstart, cend, ctext, sep in clauses:
        crefs = [row for row in refs if cstart <= row[0] < cend]
        opener = _has_request_opener(ctext)
        if sep == "and" and not imperative_context and not list_mode:
            opener = None
        has_neg = bool(_NEGATION.search(_UNREQUEST.sub("", ctext)))
        has_unrequest = bool(_UNREQUEST.search(ctext))
        approx_verb = bool(re.search(
            r"(?i)\b\w*(?:work|fix|approve|handle|take|start|implement|investigate|"
            r"review|assign|claim|own)\w*\b", ctext))
        if opener is not None:
            clause_active = True
            after = ctext[opener.end():]
            if has_unrequest or _NEGATION.search(_UNREQUEST.sub("", after)):
                active = False
            else:
                active = True
        elif has_unrequest or has_neg or approx_verb:
            clause_active = False
            active = False
        elif list_mode:
            clause_active = True
            active = True
        else:
            clause_active = active is True
            if clause_active and crefs and not _only_refs_remainders(ctext, crefs, cstart):
                clause_active = False
                active = False
        if not crefs or not clause_active:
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
        bullet = bool(_BULLET_LINE.match(raw_line))
        if list_mode and not bullet:
            list_mode = False
        line_pairs: List[Tuple[str, int]] = []
        for sentence in _sentences(line):
            extra: List[Tuple[int, int, str, int]] = []
            if list_mode and bullet and repo_default:
                found = re.match(r"^(?:[-*•]|\d+[.)])?\s*#?(\d{1,7})\b", sentence)
                if found and not _NEGATION.search(sentence[:found.start(1)]):
                    extra.append((found.start(1), found.end(1), repo_default,
                                  int(found.group(1))))
            pairs = _approved_in_sentence(
                sentence, repo_default, list_mode=bool(list_mode and bullet),
                extra=extra)
            add(pairs)
            line_pairs.extend(pairs)
        opened = _has_request_opener(line.lstrip("-*•0123456789.) ")) is not None
        if opened and _LIST_HINT.search(line):
            list_mode = True
        elif list_mode and not bullet:
            list_mode = False
    return out


def is_work_request(text: Any) -> bool:
    """Whether an admin Telegram message is clearly an imperative work request (#1014).

    Deny by default: only a direct, positive, non-question imperative with an object counts.
    Questions, discussions, declarative statements and status lines ("Design done", "Fix
    pending", "Work on X is in progress"), headings, negations, blockquotes, fenced code and
    quoted spans approve nothing, so the transport falls back to the approval card.
    """
    body = _unquoted(text)
    if not body.strip() or _RETRACTION.search(body):
        return False
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        addressed = _strip_addresses(line)
        if _GO_AHEAD_ONLY.match(addressed) or _GO_AHEAD_ONLY.match(line):
            return True
        for sentence in _sentences(addressed):
            stripped = _strip_addresses(sentence)
            opener = _WORK_REQUEST_OPENER.match(stripped)
            if _is_question(sentence):
                # A polite request ("Can you fix the failed test?") with a work verb is not
                # a question; every other question sentence is skipped.
                polite = bool(re.match(
                    r"(?i)^(?:please\s+)?(?:can|could|would)\s+you\b", stripped))
                if not (polite and opener is not None):
                    continue
            if opener is None:
                continue
            has_prefix = bool((opener.group("prefix") or "").strip())
            remainder = stripped[opener.end():]
            first_clause = re.split(r"[,;]|\bbut\b|\band\b", remainder)[0]
            probe = _UNREQUEST.sub("", first_clause)
            # A negation in the clause carrying the request ("Please do not work on ...")
            # withdraws it; a negation about another item in a later clause ("..., not Y")
            # does not turn a clear request into a question.
            if _UNREQUEST.search(sentence) or _NEGATION.search(probe):
                continue
            # A colon heading ("Open issue: auth timeout") is not a request unless it
            # introduces a list ("Please fix the following issues:").
            if _COLON_NOT_URL.search(remainder) and not _LIST_HINT.search(sentence):
                continue
            raw_object = [raw.strip(".,;:!?()[]{}\"'")
                          for raw in _TOKEN_RE.findall(remainder)
                          if raw.strip(".,;:!?()[]{}\"'").lower() not in _ACTION_FILLER]
            raw_object = [token for token in raw_object if token]
            object_tokens = [token.lower() for token in raw_object]
            if not object_tokens:
                continue                       # a bare verb ("Please fix") is unclear
            action_text = str(opener.group("action") or "").strip().lower()
            if not has_prefix and " " not in action_text:
                first_object = object_tokens[0]
                first_raw = raw_object[0]
                if first_object not in _OBJECT_STARTERS \
                        and not re.search(r"[#0-9/@.\\-]", first_raw) \
                        and not any(ch.isupper() for ch in first_raw):
                    continue                   # heading/noun phrase ("Design notes", "Plan for X")
            if not has_prefix and len(object_tokens) == 1:
                only = object_tokens[0]
                only_raw = raw_object[0]
                if only not in _PRONOUN_OBJECTS and not re.search(r"[#0-9/@.\\-]", only_raw) \
                        and not any(ch.isupper() for ch in only_raw):
                    continue                   # a heading-like lone common noun ("Design notes")
            if _contains_statement(remainder, has_prefix=has_prefix):
                continue
            return True
    return False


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
    clauses = _clauses(sentence)
    first_text = clauses[0][2] if clauses else sentence
    imperative_context = bool(
        _has_unapproval_opener(first_text) is not None
        or _has_request_opener(first_text) is not None
        or re.match(r"(?i)^(?:please\s+)?(?:don't|do\s+not)\b",
                    _strip_addresses(first_text)))
    out: List[Tuple[str, int]] = []
    active = False
    for cstart, cend, ctext, sep in clauses:
        crefs = [row for row in refs if cstart <= row[0] < cend]
        opener = _has_unapproval_opener(ctext)
        if sep == "and" and not imperative_context:
            opener = None
        if opener is not None:
            active = True
        elif _REQUEST_VERB.search(ctext):
            active = False
        elif _NEGATION.search(_UNREQUEST.sub("", ctext)):
            active = False
        elif _UNREQUEST.search(ctext):
            active = False
        if not crefs or not active:
            continue
        if opener is None and not _only_refs_remainders(ctext, crefs, cstart):
            active = False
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


def waiting_record(store: Any, repo: str, number: int) -> Optional[Dict[str, Any]]:
    """The stored waiting-for-topic record for ``repo#number``, or None."""
    if store is None or not getattr(store, "ready", False):
        return None
    try:
        value = store.read(K.waiting(repo, number))
    except Exception:                              # noqa: BLE001 - fail closed
        return None
    return dict(value) if isinstance(value, dict) else None


def is_waiting(store: Any, repo: str, number: int) -> bool:
    return waiting_record(store, repo, number) is not None


def waiting_items(store: Any) -> List[Tuple[str, int, Dict[str, Any]]]:
    """Every waiting mark in the store, oldest first: ``(repo, number, record)``."""
    if store is None or not getattr(store, "ready", False):
        return []
    out: List[Tuple[str, int, Dict[str, Any]]] = []
    try:
        keys = [key for key in store.keys(K.WAITING_PREFIX)
                if K.waiting_of(key) is not None]
    except Exception:                              # noqa: BLE001
        return []
    for key in keys:
        parsed = K.waiting_of(key)
        value = store.read(key)
        if parsed is None or not isinstance(value, dict):
            continue
        out.append((parsed[0], parsed[1], dict(value)))
    out.sort(key=lambda item: (str(item[2].get("at") or ""), item[0], item[1]))
    return out


async def mark_waiting(store: Any, repo: str, number: int, *, ref: str = "",
                       kind: str = "issue", title: str = "", project: str = "",
                       by: str = "", manual: bool = False, at: str = "") -> bool:
    """Mark ``repo#number`` as approved and waiting for a topic (#980)."""
    if store is None or not getattr(store, "ready", False):
        return False
    repo_s = str(repo or "").strip()
    try:
        num = int(number)
    except (TypeError, ValueError):
        return False
    if not repo_s or "/" not in repo_s or num <= 0:
        return False
    key = K.waiting(repo_s, num)
    try:
        await store.refresh()
        existing = store.read(key)
    except Exception:                              # noqa: BLE001 - fail closed
        return False
    old = dict(existing) if isinstance(existing, dict) else {}
    record = {
        "repo": repo_s,
        "number": num,
        "ref": str(ref or old.get("ref") or ""),
        "kind": str(kind or old.get("kind") or "issue"),
        "title": str(title or old.get("title") or ""),
        "project": str(project or old.get("project") or ""),
        "by": str(by or old.get("by") or ""),
        "manual": bool(manual),
        "at": str(old.get("at") or at or ""),
    }
    if old and all(old.get(field) == value for field, value in record.items()
                   if field != "at"):
        return True
    try:
        result = await store.write(key, record)
    except Exception:                              # noqa: BLE001 - never fatal
        logger.warning("approvals: could not mark %s#%s waiting", repo_s, num,
                       exc_info=True)
        return False
    if getattr(result, "applied", result):
        return True
    try:
        await store.refresh()
        return isinstance(store.read(key), dict)
    except Exception:                              # noqa: BLE001
        return False


async def clear_waiting(store: Any, repo: str, number: int) -> bool:
    """Clear a waiting mark once the item has an open work link (or is refused)."""
    if store is None or not getattr(store, "ready", False):
        return False
    repo_s = str(repo or "").strip()
    try:
        num = int(number)
    except (TypeError, ValueError):
        return False
    if not repo_s or "/" not in repo_s or num <= 0:
        return False
    key = K.waiting(repo_s, num)
    try:
        await store.refresh()
        if store.read(key) is None:
            return True
        result = await store.write(key, None)
        return bool(getattr(result, "applied", result))
    except Exception:                              # noqa: BLE001
        logger.warning("approvals: could not clear waiting mark %s", key, exc_info=True)
        return False


#: Approval sources that are inferred, not the admin acting on this item directly; an
#: explicit denial always beats them (#967 security review, #1014).
_AUTOMATIC_SOURCES = frozenset({"inherited", "admin-topic-request"})


def is_denied(store: Any, repo: str, number: int) -> bool:
    """Whether an explicit denial (Dismiss / unapprove) is stored for ``repo#number``."""
    return _record_decision(approval_record(store, repo, number)) is False


async def record_approvals(store: Any, requests: Sequence[Dict[str, Any]]
                           ) -> List[bool]:
    """Record several approvals in one batched store write (#1038), per-item results.

    Each request names ``repo``, ``number`` and optionally ``by``, ``source``, ``at``,
    ``inherited_from`` and ``from_message``; the result at each index is what
    :func:`record_approval` would return for that item, and CAS conflicts fall back to
    reading the stored decision as before.
    """
    if not requests:
        return []
    if store is None or not getattr(store, "ready", False):
        return [False] * len(requests)
    try:
        await store.refresh()
    except Exception:                              # noqa: BLE001 - fail closed
        return [False] * len(requests)
    results: List[Optional[bool]] = [None] * len(requests)
    pending: List[Tuple[int, str, Dict[str, Any]]] = []
    for index, request in enumerate(requests):
        repo_s = str(request.get("repo") or "").strip()
        try:
            num = int(request.get("number"))
        except (TypeError, ValueError):
            results[index] = False
            continue
        if not repo_s or "/" not in repo_s or num <= 0:
            results[index] = False
            continue
        source_raw = request.get("source", "admin-message")
        source = "admin-message" if source_raw is None else str(source_raw)
        key = K.approval(repo_s, num)
        try:
            existing = store.read(key)
        except Exception:                          # noqa: BLE001 - fail closed
            results[index] = False
            continue
        decision = _record_decision(existing)
        if decision is True:
            results[index] = True
            continue
        if decision is False and source in _AUTOMATIC_SOURCES:
            results[index] = False
            continue
        record: Dict[str, Any] = {
            "approved": True,
            "repo": repo_s.lower(),
            "number": num,
            "by": str(request.get("by") or ""),
            "source": source,
        }
        if request.get("at"):
            record["at"] = str(request["at"])
        if request.get("inherited_from"):
            record["inherited_from"] = str(request["inherited_from"])
        if request.get("from_message"):
            record["from_message"] = dict(request["from_message"])
        pending.append((index, key, record))
    failed: List[Tuple[int, str, Dict[str, Any]]] = []
    if pending:
        try:
            written = await store.write_many([(key, record)
                                              for _index, key, record in pending])
        except Exception:                          # noqa: BLE001 - approval write never fatal
            logger.warning("approvals: could not record %d approval(s)", len(pending),
                           exc_info=True)
            written = []
        if written:
            for (index, _key, _record), result in zip(pending, written):
                results[index] = bool(getattr(result, "applied", False))
            failed = [item for item, result in zip(pending, written)
                      if not getattr(result, "applied", False)]
        else:
            for index, _key, _record in pending:
                results[index] = False
            failed = []
        if failed:
            try:
                await store.refresh()
            except Exception:                      # noqa: BLE001
                pass
            for index, key, _record in failed:
                try:
                    results[index] = _record_decision(store.read(key)) is True
                except Exception:                  # noqa: BLE001 - unreadable fails closed
                    results[index] = False
    return [bool(result) for result in results]


async def record_approval(store: Any, repo: str, number: int, *, by: str = "",
                          source: str = "admin-message", at: str = "",
                          inherited_from: str = "",
                          from_message: Optional[Dict[str, Any]] = None) -> bool:
    """Record the admin's approval for ``repo#number``; True when it is now approved."""
    outcomes = await record_approvals(store, [{
        "repo": repo, "number": number, "by": by, "source": source, "at": at,
        "inherited_from": inherited_from, "from_message": from_message,
    }])
    return bool(outcomes and outcomes[0])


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
        await clear_waiting(store, repo_s, num)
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
        await clear_waiting(store, repo_s, num)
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


#: How many referenced items one new issue is checked against. More than this is held.
OUTSIDE_REF_CAP = 20


def referenced_items(body: Any, repo: str) -> List[int]:
    """Every issue/PR of *repo* that *body* mentions, as ``#N``, ``owner/name#N`` or a URL."""
    name = re.escape(str(repo or ""))
    found = re.findall(rf"(?i)(?:(?<![\w/&-])|(?<![\w/.-]){name})#(\d+)\b"
                       rf"|github\.com/{name}/(?:issues|pull)/(\d+)\b", str(body or ""))
    out: List[int] = []
    for plain, linked in found:
        number = int(plain or linked)
        if number > 0 and number not in out:
            out.append(number)
    return out


def admin_approved_at(store: Any, repo: str, number: int) -> str:
    """When the admin approved ``repo#number`` in person, following inherited approvals up to
    the item the admin did approve. ``""`` when that is unknown (a pre-#971 snapshot)."""
    for _hop in range(5):
        record = approval_record(store, repo, number)
        if not isinstance(record, dict) or _record_decision(record) is not True:
            return ""
        source = str(record.get("source") or "")
        if source != "inherited":
            return str(record.get("at") or "") if source not in ("", "legacy") else ""
        parent = parse_github_item(record.get("inherited_from"))
        if parent is None:
            return ""
        repo, number = parent
    return ""


def _after(stamp: str, moment: str) -> bool:
    """Whether ISO time *stamp* is later than *moment*; True when either cannot be read."""
    try:
        first, second = (datetime.fromisoformat(str(t).strip().replace("Z", "+00:00"))
                         for t in (stamp, moment))
        return first > second
    except (TypeError, ValueError):                # unreadable, or one without a time zone
        return True


def outside_sources(client: Any, store: Any, repo: str, number: int, *, body: Any,
                    parents: Sequence[int] = (), covered: str = "") -> Optional[str]:
    """Why ``repo#number`` may rest on outside text, or None when it does not.

    An issue a bot files never gets approval on its own when an outside account commented on
    it, on an item it mentions, or on an item its parents mention: whether that idea may enter
    the work is the admin's decision, made on that issue's own card. Comments last changed
    before *covered*, the time the admin approved the parent, do not count: the admin decided
    with them on the page. Blocking calls to GitHub;
    anything unreadable is a reason too, so the caller fails closed.
    """
    reader = getattr(client, "outside_voices", None)
    if not callable(reader):
        return "GitHub could not be read for outside comments"
    own = int(number)
    first = [int(p) for p in parents if int(p) != own]
    queue = [own, *first]
    queue += [n for n in referenced_items(body, repo) if n not in queue]
    at = 0
    while at < len(queue):
        if at >= OUTSIDE_REF_CAP:
            return f"it refers to more than {OUTSIDE_REF_CAP} items"
        item = queue[at]
        at += 1
        try:
            said = reader(repo, item)
            names = sorted({who for who, at in said["comments"] if _after(at, covered)})
            author = str(said["author"] or "")
            text = said.get("body") or ""
        except Exception:                          # noqa: BLE001 - unreadable fails closed
            logger.debug("approvals: could not read outside comments on %s#%s", repo, item,
                         exc_info=True)
            return f"#{item} could not be read for outside comments"
        if names:
            return f"outside comment on #{item} by {', '.join(names[:3])}"
        if author and not is_approved(store, repo, item):
            return f"#{item} was opened by an outside account ({author}) and is not approved"
        if item in first:
            queue += [n for n in referenced_items(text, repo) if n not in queue]
    return None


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
