"""Who is building an item: one shared record per item, checked before a build starts (#1067).

A developer turn starts because a message names a bot, not because an ``ASSIGN:`` line was
accepted. So before such a turn runs, code claims ``build/<repo>#<n>`` in the shared store:
the bot, the topic it runs in and since when. Another start on the same item is refused with
one line to the coordinator; an open pull request for the item stops a bot other than its
author. A record left by an offline or frozen bot is taken over; a reassignment moves it and
stops the old developer's turn. The record ends when the item or its PR closes, when the
developer hands it back, and on a reassignment.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from swarmly.state import keys as K

logger = logging.getLogger("swarmly.telegram.builds")

_ISSUE_URL = re.compile(r"https?://github\.com/([^/\s]+/[^/\s]+)/issues/(\d{1,7})\b", re.I)
_REPO_HASH = re.compile(r"(?<![\w/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,7})\b")
_BARE = re.compile(r"(?<![\w/])#(\d{1,7})\b")
_PR_BRANCH = re.compile(r"(?:^|/)(\d{1,7})(?:-|_|$)")
_PR_URL = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)", re.I)
_HANDLE = re.compile(r"@([A-Za-z0-9_]+)")
_START_REFUSAL = re.compile(r"\bnot started:\s")

#: The request actions of each role, as worded in swarm messages (#1079). The bot's role in
#: the request decides whether the build check runs: a review/QA/security/design ask is not
#: a build whatever status words ("fixed", "the fix moves") sit around it.
_REVIEW_VERB = (
    r"(?:re-?(?:review|test|check|verify|run|audit)(?:s|ing)?|review(?:s|ing)?|"
    r"code[- ]review|pr[- ]review|validate|validation|sign[ -]?off|"
    r"qa(?:[- ]tester)?|run qa|do qa|quality assurance|security(?:[- ]review|[- ]reviewer)?|"
    r"audit(?:s|ing)?|verify|verification|test(?:s|ing)?|check(?:s|ing)?|"
    r"inspect(?:s|ing)?|assess(?:es|ing)?|evaluate|critique|design(?:s|ing)?|"
    r"architect(?:ure)?|research|look at|look into|take a look(?: at)?|comment on)")
#: Build request verbs are not their past-tense status forms (#1079): "findings are fixed"
#: or "fixed and pushed" describe state, not an ask to build.
_BUILD_VERB = (
    r"(?:build(?:s|ing)?|implement(?:s|ing)?|fix(?:es|ing)?|code|coding|"
    r"patch(?:es|ing)?|develop(?:s|ing)?|work on|"
    r"open (?:a |the )?(?:pr|pull request)|create (?:a |the )?(?:pr|pull request)|"
    r"push(?:es|ing)?|ship(?:s|ping)?|refactor(?:s|ing)?|debug(?:s|ging)?|"
    r"writ(?:e|es|ing)|change(?:s|ing)?|edit(?:s|ing)?|update(?:s|ing)?|"
    r"resolve(?:s|ing)?|take(?! a look)|start(?:s|ing)?|make the change)")
#: A verb followed by a status word ("fix moves", "review is in") is a state, not an ask.
_STATUS_AFTER = (
    r"(?!\s+(?:is|are|was|were|has|have|had|will|would|can|could|should|may|might|must|"
    r"done|pending|needed|ready|in|passed|failed|moves?|landed|merged|complete|completed|"
    r"green|red|remaining)\b)")
_REVIEW_START = re.compile(r"(?i)^" + _REVIEW_VERB + _STATUS_AFTER)
_BUILD_START = re.compile(r"(?i)^" + _BUILD_VERB + _STATUS_AFTER)
_TRIGGERED = re.compile(
    r"(?i)\b(?:i need you to|we need you to|you need to|asking you to|asked you to|"
    r"ask you to|need you to|would you|will you|could you|can you|go ahead and|"
    r"help me|your job is to|please|kindly|mind|you to)\s+(?P<verb>"
    + _REVIEW_VERB + r"|" + _BUILD_VERB + r")(?![a-z])")
_REVIEW_FULL = re.compile(r"(?i)^" + _REVIEW_VERB + r"$")
_AS_REVIEW = re.compile(
    r"(?i)\bas\s+(?:the\s+|a\s+)?(?:reviewer|re-?review(?:er)?|qa(?:[- ]tester)?|"
    r"security[- ]reviewer|architect|designer)\b")
_AS_DEVELOPER = re.compile(r"(?i)\bas\s+(?:the\s+|a\s+)?developer\b")
_REVIEW_PHRASE = re.compile(
    r"(?i)(?:"
    r"\b(?:ready|up|good|done) for (?:a |the )?(?:re-?review|review|qa|security review|design)\b"
    r"|\b(?:needs?|wants?|awaiting|for) (?:a |the |your )?"
    r"(?:re-?review|review|qa|security review|design)\b"
    r"|\byour (?:re-?review|review|qa|security review|design|verdict)\b"
    r"|\b(?:re-?review|review|qa|security review|design) "
    r"(?:needed|requested|pending|request)\b"
    r"|\b(?:needs?|wants?) your (?:re-?review|review|qa|security review|design)\b"
    r")")
_REVIEW_ANY = re.compile(r"(?i)(?<![a-z])" + _REVIEW_VERB + r"(?![a-z])")
_BUILD_ANY = re.compile(r"(?i)(?<![a-z])" + _BUILD_VERB + r"(?![a-z])")
_LEAD_PART = re.compile(
    r"(?i)^(?:"
    r"[\s:;,.()\[\]\-\u2013\u2014\u2022*]+"
    r"|@\w+[:,]?"
    r"|\[[^\]\n]{1,40}\]"
    r"|(?:start|begin|continue|proceed with|go ahead with|do|run|perform|carry out|give)"
    r"\s+(?:the\s+|a\s+|an\s+)?(?=(?:re-?review(?:ing)?|(?:code|pr|security|"
    r"pull[- ]request)[- ]review(?:ing)?|review(?:ing)?|qa|security|design|testing|"
    r"verification|audit|test)\b)"
    r"|(?:please|kindly|ok|okay|so|now|also|then|and|just|hi|hey|"
    r"i need you to|we need you to|you need to|you should|you must|"
    r"can you|could you|would you|will you|mind|go ahead and|help)(?=[\s,:]|$)"
    r")")
_CLAUSE_SPLIT = re.compile(r"(?<=[.!?])\s+|\s*[;\n]\s*|\s+[\u2014\u2013]\s+|\s+-\s+")
def _norm(name: Any) -> str:
    return K.norm(str(name or "").strip().lstrip("@"))


def _default_repo(channel: Any, event: Any) -> str:
    fn = getattr(channel, "_message_default_repo", None)
    if callable(fn):
        try:
            repo = str(fn(event) or "").strip()
            if repo:
                return repo
        except Exception:                          # noqa: BLE001 - fall through
            pass
    return ""


def _topic_ids(channel: Any) -> List[int]:
    topics = getattr(channel, "topics", None)
    entries = getattr(topics, "entries", None)
    if not callable(entries):
        return []
    try:
        return [int(tid) for _chat, tid, _name in entries()]
    except Exception:                              # noqa: BLE001
        return []


def github_refs(text: str, default_repo: str = "", topic_ids: Iterable[int] = ()
                ) -> List[Tuple[str, int]]:
    """Issue items named in *text* (a GitHub issue URL, owner/repo#N, or a bare #N)."""
    body = str(text or "")
    skip = {int(value) for value in topic_ids or ()}
    found: List[Tuple[int, str, int]] = []
    used: List[Tuple[int, int]] = []

    def add(pos: int, repo: str, number: int) -> None:
        if not repo or number <= 0:
            return
        item = (pos, repo.lower(), int(number))
        if not any(one[1] == item[1] and one[2] == item[2] for one in found):
            found.append(item)

    for match in _ISSUE_URL.finditer(body):
        add(match.start(), match.group(1), int(match.group(2)))
        used.append((match.start(), match.end()))
    for match in _REPO_HASH.finditer(body):
        if any(start <= match.start() < end for start, end in used):
            continue
        add(match.start(), match.group(1), int(match.group(2)))
        used.append((match.start(), match.end()))
    for match in _BARE.finditer(body):
        if any(start <= match.start() < end for start, end in used):
            continue
        number = int(match.group(1))
        if number in skip:
            continue
        tail = body[match.end():match.end() + 3]
        bracketed = match.start() > 0 and body[match.start() - 1] == "("
        if tail.startswith("\u2026") or (bracketed and tail.startswith("...")):
            continue                               # a title cut mid-number, not a ref
        before = body[max(0, match.start() - 12):match.start()]
        if re.search(r"(?i)(?:\bPR\s*#?|/pull/)\s*$", before):
            continue
        add(match.start(), default_repo, number)
    found.sort(key=lambda row: row[0])
    return [(repo, number) for _pos, repo, number in found]


def _link_item(link: Any) -> Optional[Tuple[str, int]]:
    from swarmly.state.approvals import parse_github_item
    ref = link.get("ref") if isinstance(link, dict) else getattr(link, "ref", "")
    item = parse_github_item(ref)
    return (item[0].lower(), int(item[1])) if item else None


def _topic_links(channel: Any, thread_id: Optional[int]) -> List[Dict[str, Any]]:
    if thread_id is None:
        return []
    link = getattr(channel, "state_link", None)
    store = getattr(link, "store", None)
    if store is None or not getattr(store, "ready", False):
        return []
    data = store.read(K.topic(int(thread_id))) or {}
    return [dict(row) for row in (data.get("links") or []) if isinstance(row, dict)]


def _row_role(row: Dict[str, Any]) -> str:
    return str(row.get("role") or row.get("as") or "").strip().lower()


def _sources(channel: Any) -> Tuple[Any, Any]:
    return (getattr(getattr(channel, "state_link", None), "store", None),
            getattr(channel, "config", None))


def _same(channel: Any, one: Any, other: Any) -> bool:
    """#1082: compare two bot names (alias or handle) through the shared resolver."""
    from swarmly.telegram.bot_names import same_bot
    store, config = _sources(channel)
    return same_bot(one, other, store=store, config=config)


def _role_of(channel: Any, agent: str, link: Dict[str, Any]) -> str:
    for row in link.get("assignees") or ():
        if isinstance(row, dict) and _same(channel, row.get("agent"), agent):
            return _row_role(row)
    return ""


def _assigns_me(channel: Any, text: str) -> List[Any]:
    from swarmly.state.links import AssignLine, parse_lines
    me = channel.config.identity.alias
    return [line for line in parse_lines(text or "")
            if isinstance(line, AssignLine)
            and _same(channel, line.agent, me)]


def _resolve_ref(ref: str, links: List[Dict[str, Any]], default_repo: str
                 ) -> Optional[Tuple[str, int]]:
    from swarmly.state.approvals import parse_github_item
    token = str(ref or "").strip()
    for link in links:
        if _norm(link.get("id")) == _norm(token):
            return _link_item(link)
        title = str(link.get("title") or "").strip()
        if title and title == token and _link_item(link):
            return _link_item(link)
    item = parse_github_item(token)
    if item is not None:
        return item[0].lower(), int(item[1])
    found = re.fullmatch(r"#(\d{1,7})", token)
    if found and default_repo:
        return default_repo.lower(), int(found.group(1))
    return None


def _names_for(channel: Any) -> Tuple[List[str], List[str]]:
    """This bot's names (alias/name/username) and every known bot name in the swarm."""
    identity = channel.config.identity
    mine: List[str] = []
    for name in (identity.alias, identity.name, identity.username):
        raw = str(name or "").strip().lstrip("@")
        if raw and raw.lower() not in {one.lower() for one in mine}:
            mine.append(raw)
    known = list(mine)
    for alias, target in (getattr(channel.config, "peers", {}) or {}).items():
        for name in (alias, target):
            raw = str(name or "").strip().lstrip("@")
            if raw and raw.lower() not in {one.lower() for one in known}:
                known.append(raw)
    return mine, known


def _addressed_text(channel: Any, text: str) -> str:
    """Only the part of *text* addressed to this bot (#1079).

    A multi-recipient message carries other bots' asks; their words decide their work, never
    this bot's role. A message that names only this bot keeps its own words from its handle.
    """
    body = str(text or "")
    mine, known = _names_for(channel)
    mine_l = {name.lower() for name in mine}
    known_l = {name.lower() for name in known}
    matches = [(m.start(), m.end(), m.group(1).lower())
               for m in _HANDLE.finditer(body)]
    my_matches = [m for m in matches if m[2] in mine_l]
    if not my_matches:
        names = "|".join(re.escape(name) for name in sorted(mine, key=len, reverse=True))
        own = re.match(rf"(?i)^\s*(?:\[[^\]\n]{{1,40}}\]\s*)?(?:{names})\s*[:,]\s*",
                       body) if names else None
        return body[own.end():].strip() if own is not None else body
    other_matches = [m for m in matches if m[2] in known_l and m[2] not in mine_l]
    if not other_matches:
        return body[my_matches[0][0]:].strip()
    pieces: List[str] = []
    from swarmly.telegram.handoff_split import handoff_blocks
    for handle, block in handoff_blocks(body):
        if handle.lower() in mine_l:
            pieces.append(block)
    for line in body.splitlines():
        spots = [(m.start(), m.end(), m.group(1).lower())
                 for m in _HANDLE.finditer(line)
                 if m.group(1).lower() in known_l]
        if not any(name in mine_l for _s, _e, name in spots):
            continue
        for idx, (start, _end, name) in enumerate(spots):
            if name not in mine_l:
                continue
            stop = spots[idx + 1][0] if idx + 1 < len(spots) else len(line)
            pieces.append(line[start:stop].strip())
    joined = "\n".join(piece for piece in pieces if piece).strip()
    return joined or body


def _strip_request_lead(text: str) -> str:
    body = str(text or "").strip()
    while body:
        match = _LEAD_PART.match(body)
        if match is None or match.end() == 0:
            break
        body = body[match.end():].lstrip()
    return body


def _classify_request(text: str) -> str:
    """The role *text* asks of the bot: "review", "build", or "unclear".

    The first clause with a request action decides. An action is a verb at the clause's start
    (after a handle/politeness prefix) or after a request trigger ("please", "can you", ...).
    Words elsewhere are context, not the role: "check that findings are fixed" is review work.
    """
    mine = str(text or "")
    for clause in _CLAUSE_SPLIT.split(mine):
        head = _strip_request_lead(clause)
        if not head:
            continue
        if _REVIEW_START.match(head):
            return "review"
        if _BUILD_START.match(head):
            return "build"
        match = _TRIGGERED.search(head)
        if match is not None:
            verb = match.group("verb")
            return "review" if _REVIEW_FULL.match(verb) else "build"
    if _AS_REVIEW.search(mine):
        return "review"
    if _AS_DEVELOPER.search(mine):
        return "build"
    if _REVIEW_PHRASE.search(mine):
        return "review"
    if _REVIEW_ANY.search(mine) and not _BUILD_ANY.search(mine):
        return "review"
    return "unclear"


def request_role(channel: Any, text: str) -> str:
    """This bot's role in the request: explicit ASSIGN role, else its addressed ask."""
    assigned = _assigns_me(channel, str(text or ""))
    roles = {str(line.role or "").lower() for line in assigned}
    if assigned:
        return "build" if "developer" in roles else "review"
    return _classify_request(_addressed_text(channel, str(text or "")))


def is_start_refusal(text: str) -> bool:
    """Whether *text* is a build start refusal notice, not an answer (#1079)."""
    return bool(_START_REFUSAL.search(str(text or "")))


def build_items_for_turn(channel: Any, event: Any) -> List[Tuple[str, int]]:
    """The items this turn is about to build, or [] for any other turn (review, QA, design)."""
    event.__dict__["_build_unclear"] = False
    if getattr(event, "self_task", False):
        return []
    text = str(getattr(event, "text", "") or "")
    if not text or getattr(event, "thread_id", None) is None:
        return []
    if not getattr(event, "from_model", False) and is_start_refusal(text):
        return []                                  # a refusal wake is not a new build ask
    me = channel.config.identity.alias
    default_repo = _default_repo(channel, event)
    links = _topic_links(channel, event.thread_id)
    assigned = _assigns_me(channel, text)
    roles = {str(line.role or "").lower() for line in assigned}
    if assigned and "developer" not in roles:
        return []                                  # explicitly a reviewer/QA/design assignment
    config_role = str(getattr(channel.config.identity, "role", "") or "").strip().lower()
    explicit_dev = "developer" in roles
    if not explicit_dev and config_role != "developer" and config_role != "":
        return []
    mine = _addressed_text(channel, text)
    role = "build" if explicit_dev else _classify_request(mine)
    if role == "review":
        return []
    if role == "unclear":
        event.__dict__["_build_unclear"] = True
    candidates: List[Tuple[str, int]] = []
    if explicit_dev:
        for line in assigned:
            if str(line.role or "").lower() != "developer":
                continue
            item = _resolve_ref(line.ref, links, default_repo)
            if item is not None and item not in candidates:
                candidates.append(item)
    if not candidates:
        for item in github_refs(mine, default_repo, _topic_ids(channel)):
            if item not in candidates:
                candidates.append(item)
    if not candidates:
        work = [link for link in links
                if link.get("role") == "work"
                and str(link.get("status") or "open") == "open"]
        mine = [_link_item(link) for link in work
                if _role_of(channel, me, link) == "developer"]
        mine = [item for item in mine if item is not None]
        if mine:
            candidates = list(dict.fromkeys(mine))
        elif len(work) == 1 and _link_item(work[0]) is not None:
            candidates = [_link_item(work[0])]
    kept: List[Tuple[str, int]] = []
    for repo, number in candidates:
        matching = [link for link in links if _link_item(link) == (repo, number)]
        if matching:
            kinds = [str(link.get("role") or "") for link in matching]
            if "work" not in kinds:
                continue                           # a tracking/reference item, not work
            my_roles = {_role_of(channel, me, link) for link in matching} - {""}
            if my_roles and "developer" not in my_roles and not explicit_dev:
                continue                           # this bot's part here is review/QA/design
        if (repo, number) not in kept:
            kept.append((repo, number))
    return kept


def pr_author(pr: Dict[str, Any], channel: Any, fallback: str = "") -> str:
    """The bot that owns *pr*: its branch prefix, else the record's agent, else unknown."""
    from swarmly.telegram.bot_names import resolve_bot
    store, config = _sources(channel)
    branch = str(pr.get("headRefName") or pr.get("branch") or "")
    head = pr.get("head")
    if not branch and isinstance(head, dict):
        branch = str(head.get("ref") or "")
    if "/" in branch:
        prefix = branch.split("/", 1)[0]
        found = resolve_bot(prefix, store=store, config=config)
        if found.ok:
            return found.alias
    if fallback:
        found = resolve_bot(fallback, store=store, config=config)
        return found.alias if found.ok else _norm(fallback)
    author = pr.get("author")
    login = author.get("login") if isinstance(author, dict) else author
    found = resolve_bot(login, store=store, config=config)
    return found.alias if found.ok else ""


def _is_me(who: str, channel: Any) -> bool:
    return _same(channel, who, channel.config.identity.alias)


def _pr_matches(pr: Dict[str, Any], number: int) -> bool:
    from swarmly.state.approvals import parent_refs
    if int(number) in parent_refs(pr.get("body") or ""):
        return True
    branch = str(pr.get("headRefName") or pr.get("branch") or "")
    head = pr.get("head")
    if not branch and isinstance(head, dict):
        branch = str(head.get("ref") or "")
    return str(int(number)) in {str(int(hit)) for hit in _PR_BRANCH.findall(branch)}


def github_client(channel: Any) -> Any:
    """The GitHub client to read open PRs with, or None when none is configured."""
    injected = getattr(channel, "_gh_client", None)
    if injected is not None:
        return injected
    github = getattr(getattr(channel, "config", None), "github", None)
    if github is None:
        return None
    if str(getattr(github, "login", "") or "").strip() or getattr(github, "logins", None):
        maker = getattr(channel, "_github_client", None)
        if callable(maker):
            try:
                return maker()
            except Exception:                      # noqa: BLE001 - unreadable is unknown
                return None
    return None


async def _open_prs(channel: Any, store: Any, repo: str, number: int,
                    record: Optional[Dict[str, Any]] = None,
                    client: Any = None) -> List[Dict[str, Any]]:
    """Open PRs for ``repo#number``: registry stubs merged with GitHub's PR metadata."""
    by_number: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []
    extras: List[Dict[str, Any]] = []
    for key in store.keys("topic/"):
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = store.read(key) or {}
        for link in data.get("links") or ():
            if not isinstance(link, dict) or link.get("role") != "work" \
                    or str(link.get("status") or "open") != "open":
                continue
            kind = str(link.get("kind") or "").lower()
            ref = str(link.get("ref") or "")
            if kind != "pr" and "/pull/" not in ref:
                continue
            issue = str(link.get("issue") or "").strip().lower()
            parent = None
            if issue:
                from swarmly.state.approvals import parse_github_item
                parsed = parse_github_item(issue)
                parent = (parsed[0].lower(), int(parsed[1])) if parsed else None
            if parent != (repo.lower(), int(number)):
                continue
            match = _PR_URL.search(ref)
            pr_num = int(match.group(1)) if match else 0
            if pr_num <= 0:
                extras.append({"number": 0, "url": ref, "body": "", "headRefName": ""})
                continue
            if pr_num not in by_number:
                by_number[pr_num] = {"number": pr_num, "url": ref, "body": "",
                                     "headRefName": ""}
                order.append(pr_num)
    reader = client if client is not None else github_client(channel)
    rows = None
    if reader is not None and hasattr(reader, "open_prs"):
        try:
            rows = await asyncio.to_thread(reader.open_prs, repo)
        except Exception:                          # noqa: BLE001 - unknown PRs are no facts
            logger.debug("build: open_prs(%s) failed", repo, exc_info=True)
            rows = None
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        try:
            pr_num = int(row.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if pr_num <= 0 or pr_num == int(number) or not _pr_matches(row, number):
            continue
        if pr_num in by_number:
            # GitHub's full row wins over the registry stub, which has no branch/author.
            by_number[pr_num] = {**by_number[pr_num], **dict(row)}
        else:
            by_number[pr_num] = dict(row)
            order.append(pr_num)
    found = [by_number[pr_num] for pr_num in order]
    found.extend(extras)
    if not found and record and record.get("pr"):
        url = str(record["pr"])
        match = _PR_URL.search(url)
        if match:
            found.append({"number": int(match.group(1)), "url": url, "body": "",
                          "headRefName": ""})
    return found


def _label(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def _wall_now(channel: Any) -> float:
    fn = getattr(channel, "_wall", None)
    if callable(fn):
        try:
            return float(fn())
        except Exception:                          # noqa: BLE001 - fall back to time.time
            pass
    return time.time()


def _alias_for(channel: Any, name: str) -> str:
    """Resolve a handle/username to the bot's canonical alias (or return the stripped name)."""
    from swarmly.telegram.bot_names import canonical_alias
    store, config = _sources(channel)
    return canonical_alias(name, store=store, config=config)


def _display_name(channel: Any, who: str) -> str:
    return _alias_for(channel, who) if str(who or "").strip() else ""


def _lead(channel: Any) -> str:
    fn = getattr(channel, "_stall_lead", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:                          # noqa: BLE001
            pass
    return ""


def _topic_phrase(channel: Any, rec: Dict[str, Any]) -> str:
    tid = rec.get("topic")
    if tid is None:
        return "no topic"
    name = ""
    topics = getattr(channel, "topics", None)
    if topics is not None and callable(getattr(topics, "name", None)):
        try:
            chat = int(rec.get("chat") or channel.config.identity.home_channel_id or 0)
            name = str(topics.name(chat, int(tid)) or "").strip()
        except Exception:                          # noqa: BLE001
            name = ""
    return f"topic {tid}" + (f" «{name}»" if name else "")


async def _notice(channel: Any, chat_id: Any, thread_id: Any, text: str) -> None:
    send = getattr(channel, "send", None)
    if not callable(send):
        return
    try:
        await send(text, chat_id=int(chat_id) if chat_id else None,
                   thread_id=int(thread_id) if thread_id is not None else None,
                   silent=True, notice=True, allow_when_frozen=True, address_peers=False)
    except Exception:                              # noqa: BLE001 - a notice never fails a turn
        logger.warning("build: could not post notice", exc_info=True)


def block_line(channel: Any, repo: str, number: int, *, rec: Optional[Dict[str, Any]] = None,
               prs: Iterable[Dict[str, Any]] = (), same_bot: bool = False) -> str:
    label = _label(repo, number)
    pr_text = ""
    for pr in prs or ():
        num = pr.get("number")
        if num:
            pr_text = f" (PR #{num})"
            break
    if rec:
        agent = _display_name(channel, str(rec.get("agent") or "another bot"))
        where = _topic_phrase(channel, rec)
        return (f"⚠️ {label} not started: {agent} is already building it in "
                f"{where}{pr_text}.")
    pr = next(iter(prs or ()), None)
    who = pr_author(pr, channel) if pr else ""
    bot = _display_name(channel, who) if who else "another bot"
    tid = None
    if pr:
        # Prefer the topic that links the PR, when one does.
        link = getattr(channel, "state_link", None)
        store = getattr(link, "store", None)
        if store is not None and getattr(store, "ready", False) and pr.get("url"):
            for key in store.keys("topic/"):
                place = K.topic_of(key)
                if place is None or place[1] is not None:
                    continue
                data = store.read(key) or {}
                for item in data.get("links") or ():
                    if isinstance(item, dict) and str(item.get("ref") or "") == pr["url"]:
                        tid = place[0]
    where = f" in topic {tid}" if tid else ""
    return (f"⚠️ {label} not started: {bot} has an open PR{pr_text}{where}.")


async def end_record(channel: Any, store: Any, repo: str, number: int, *,
                     reason: str = "") -> bool:
    """End the build record for one item with one store write; False when none was open."""
    key = K.build(repo, number)
    try:
        await store.refresh()
        if store.read(key) is None:
            return False
        result = await store.write(key, None)
        applied = bool(getattr(result, "applied", False))
        if applied:
            logger.info("build: ended %s#%s%s", repo, number,
                        f" ({reason})" if reason else "")
        return applied
    except Exception:                              # noqa: BLE001 - retried by the beat
        logger.warning("build: could not end %s#%s", repo, number, exc_info=True)
        return False


def _ended_by_links(store: Any, repo: str, number: int) -> bool:
    for key in store.keys("topic/"):
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = store.read(key) or {}
        for link in data.get("links") or ():
            if not isinstance(link, dict) or link.get("role") != "work":
                continue
            if _link_item(link) != (repo.lower(), int(number)):
                continue
            if str(link.get("status") or "open") in ("closed", "abandoned") \
                    or str(link.get("phase") or "").lower() in ("done", "blocked"):
                return True
    return False


async def _gh_state(client: Any, repo: str, number: int) -> Optional[str]:
    if client is None or not hasattr(client, "ref_kind_state"):
        return None
    try:
        answer = await asyncio.to_thread(client.ref_kind_state, repo, int(number))
    except Exception:                              # noqa: BLE001 - unreadable is unknown
        return None
    if isinstance(answer, (tuple, list)) and len(answer) == 2:
        return str(answer[0] or "").strip().lower() or None
    return None


async def record_ended(channel: Any, store: Any, rec: Dict[str, Any], repo: str, number: int,
                       client: Any = None) -> bool:
    if _ended_by_links(store, repo, number):
        return True
    if client is None:
        return False
    state = await _gh_state(client, repo, number)
    if state in ("closed", "merged"):
        return True
    url = str(rec.get("pr") or "")
    match = _PR_URL.search(url)
    if match:
        pr_state = await _gh_state(client, repo, int(match.group(1)))
        if pr_state in ("closed", "merged"):
            return True
    return False


def _frozen_or_offline(channel: Any, agent: str) -> bool:
    want = _alias_for(channel, agent)
    try:
        frozen = list(channel.frozen_peers())
    except Exception:                              # noqa: BLE001
        frozen = []
    if any(_same(channel, agent, name) for name in frozen):
        return True
    try:
        table = channel.presence()
        now = channel.presence_clock()
        if table.is_down(want, now) or table.is_down(str(agent or "").strip(), now):
            return True
    except Exception:                              # noqa: BLE001 - unknown is not DOWN
        pass
    return False


def _developers_for(store: Any, repo: str, number: int) -> Set[str]:
    devs: Set[str] = set()
    for key in store.keys("topic/"):
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = store.read(key) or {}
        if str(data.get("status") or "open") == "closed" or data.get("archived"):
            continue
        for link in data.get("links") or ():
            if not isinstance(link, dict) or link.get("role") != "work" \
                    or str(link.get("status") or "open") != "open":
                continue
            if _link_item(link) != (repo.lower(), int(number)):
                continue
            for row in link.get("assignees") or ():
                if isinstance(row, dict) and _row_role(row) == "developer":
                    agent = str(row.get("agent") or "").strip()
                    if agent:
                        devs.add(agent)
    return devs


def _developer_elsewhere(channel: Any, store: Any, repo: str, number: int, me: str
                         ) -> Optional[Dict[str, Any]]:
    """The topic's developer of the item when it is another bot, as a record-like dict."""
    want = (repo.lower(), int(number))
    for key in store.keys("topic/"):
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = store.read(key) or {}
        if str(data.get("status") or "open") == "closed" or data.get("archived"):
            continue
        for link in data.get("links") or ():
            if not isinstance(link, dict) or link.get("role") != "work" \
                    or str(link.get("status") or "open") != "open":
                continue
            if _link_item(link) != want:
                continue
            for row in link.get("assignees") or ():
                if not isinstance(row, dict):
                    continue
                if _row_role(row) != "developer":
                    continue
                agent = str(row.get("agent") or "").strip()
                if agent and not _same(channel, agent, me):
                    return {"agent": agent, "chat": data.get("chat_id"),
                            "topic": place[0]}
    return None


def _reassigned(channel: Any, store: Any, repo: str, number: int,
                old_owner: str, me: str) -> bool:
    devs = _developers_for(store, repo, number)
    return (any(_same(channel, me, dev) for dev in devs)
            and not any(_same(channel, old_owner, dev) for dev in devs))


async def _tell_stop(channel: Any, rec: Dict[str, Any], repo: str, number: int, *,
                     new_agent: str = "", reason: str = "reassigned") -> None:
    old = str(rec.get("agent") or "").strip()
    if not old:
        return
    chat = rec.get("chat") or channel.config.identity.home_channel_id or 0
    thread = rec.get("topic")
    label = _label(repo, number)
    if new_agent:
        text = (f"Order for {label}: stop building — {old} is reassigned to {new_agent}"
                f" (topic {thread if thread is not None else 'none'}).")
    else:
        text = f"Order for {label}: stop building — {old} is stopped ({reason})."
    await _notice(channel, chat, thread, text)


def _work_link_in_topic(store: Any, repo: str, number: int,
                        thread_id: Optional[int]) -> Optional[Dict[str, Any]]:
    if store is None or thread_id is None:
        return None
    want = (str(repo or "").strip().lower(), int(number))
    try:
        data = store.read(K.topic(int(thread_id))) or {}
    except Exception:                              # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    for link in data.get("links") or ():
        if not isinstance(link, dict) or str(link.get("role") or "") != "work":
            continue
        if _link_item(link) == want:
            return link
    return None


def _item_closed(store: Any, repo: str, number: int) -> bool:
    """Whether a linked item is closed/done in any topic (for plan order waits)."""
    want = (str(repo or "").strip().lower(), int(number))
    try:
        keys = list(store.keys("topic/"))
    except Exception:                              # noqa: BLE001
        return False
    for key in keys:
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = store.read(key) or {}
        if not isinstance(data, dict):
            continue
        for link in data.get("links") or ():
            if not isinstance(link, dict) or str(link.get("role") or "") != "work":
                continue
            if _link_item(link) != want:
                continue
            if str(link.get("status") or "open").strip().lower() in (
                    "closed", "abandoned") \
                    or str(link.get("phase") or "").strip().lower() == "done":
                return True
    return False


def _accepted_plan_item(store: Any, thread_id: Optional[int], repo: str,
                        number: int) -> Optional[Dict[str, Any]]:
    if store is None or thread_id is None:
        return None
    want = (str(repo or "").strip().lower(), int(number))
    try:
        keys = list(store.keys(K.PLAN_PREFIX))
    except Exception:                              # noqa: BLE001
        return None
    for key in keys:
        if K.plan_of(key) is None:
            continue
        rec = store.read(key)
        if not isinstance(rec, dict):
            continue
        accepted_items = rec.get("accepted_items")
        if not (isinstance(accepted_items, list) and accepted_items):
            if str(rec.get("status") or "") != "accepted":
                continue
            accepted_items = rec.get("items") or ()
        try:
            if int(rec.get("topic_thread") or 0) != int(thread_id):
                continue
        except (TypeError, ValueError):
            continue
        for item in accepted_items:
            if not isinstance(item, dict):
                continue
            try:
                if (str(item.get("repo") or "").lower(),
                        int(item.get("number") or 0)) == want:
                    return item
            except (TypeError, ValueError):
                continue
    return None


async def _home_start_guard(channel: Any, event: Any, store: Any, repo: str,
                            number: int) -> Tuple[bool, str]:
    """#1069: with home_coordination on, only placed items may start here."""
    try:
        from swarmly.telegram.projects import project_home_coordination
        project = channel._project_owning_topic(event.chat_id, event.thread_id)
    except Exception:                              # noqa: BLE001
        return True, ""
    if project is None or not project_home_coordination(project):
        return True, ""
    label = _label(repo, number)
    placed = getattr(channel, "_item_placed_in_topic", None)
    ok = True
    if callable(placed):
        try:
            found = placed(store, repo, int(number), event.chat_id, event.thread_id)
            if inspect.isawaitable(found):
                found = await found
            ok = bool(found)
        except Exception:                          # noqa: BLE001 - fail closed
            ok = False
    if not ok:
        return False, (f"⚠️ {label} not started: home has not placed it in this "
                       f"topic. Send a plan or wait for home's ROUTE line.")
    link = _work_link_in_topic(store, repo, number, event.thread_id)
    if isinstance(link, dict):
        if link.get("deps_error"):
            return False, (f"⚠️ {label} not started: its `Depends on:` is "
                           f"unresolved ({link.get('deps_error')}).")
        waiting: List[str] = []
        for dep in link.get("depends_on") or []:
            parsed = re.match(r"^([^#]+)#(\d+)$", str(dep or ""))
            if parsed is None:
                continue
            if not _item_closed(store, parsed.group(1), int(parsed.group(2))):
                waiting.append(f"#{int(parsed.group(2))}")
        if waiting:
            return False, (f"⚠️ {label} not started: it waits for "
                           f"{', '.join(waiting)} (Depends on:).")
    planned = _accepted_plan_item(store, event.thread_id, repo, number)
    if isinstance(planned, dict):
        waiting = []
        for dep in planned.get("after") or []:
            parsed = re.match(r"^([^#]+)#(\d+)$", str(dep or ""))
            if parsed is None:
                continue
            if not _item_closed(store, parsed.group(1), int(parsed.group(2))):
                waiting.append(f"#{int(parsed.group(2))}")
        if waiting:
            return False, (f"⚠️ {label} not started: the plan places it after "
                           f"{', '.join(waiting)}.")
    return True, ""


async def _guarded_claim(channel: Any, event: Any, store: Any, repo: str,
                         number: int, *,
                         prs: Iterable[Dict[str, Any]] = ()) -> Tuple[bool, str]:
    ok, notice = await _home_start_guard(channel, event, store, repo, number)
    if not ok:
        return False, notice
    return await _claim(channel, event, store, repo, number, prs=prs)


async def _claim(channel: Any, event: Any, store: Any, repo: str, number: int, *,
                 prs: Iterable[Dict[str, Any]] = ()) -> Tuple[bool, str]:
    me = str(channel.config.identity.alias or "")
    key = K.build(repo, number)
    value: Dict[str, Any] = {
        "repo": repo.lower(), "number": int(number), "agent": me,
        "chat": int(event.chat_id),
        "topic": int(event.thread_id) if event.thread_id is not None else None,
        "since": _wall_now(channel), "claim": uuid.uuid4().hex[:12],
    }
    for pr in prs or ():
        if _is_me(pr_author(pr, channel), channel) and pr.get("url"):
            value["pr"] = str(pr["url"])
            break
    try:
        await store.refresh()
        base = store.version(key)
        result = await store.write(key, value, base=base, confirm=True)
        applied = bool(getattr(result, "applied", False))
        await store.refresh()
        cur = store.read(key)
        if applied and isinstance(cur, dict) and cur.get("claim") == value["claim"]:
            logger.info("build: %s started building %s#%s in topic %s",
                        me, repo, number, value["topic"])
            return True, ""
        # Lost the compare-and-set (or a lower-position line arrived while confirming).
        if isinstance(cur, dict):
            if _same(channel, cur.get("agent"), me):
                # Our own record won under another line position.
                return True, ""
            return False, block_line(channel, repo, number, rec=cur, prs=prs)
        return False, (f"⚠️ {_label(repo, number)} not started: "
                       f"could not confirm the build record; try again.")
    except Exception:                              # noqa: BLE001 - fail closed
        logger.warning("build: could not claim %s#%s", repo, number, exc_info=True)
        return False, (f"⚠️ {_label(repo, number)} not started: "
                       f"the shared store could not record the build.")


async def _claim_one(channel: Any, event: Any, store: Any, repo: str, number: int
                     ) -> Tuple[bool, str]:
    me = str(channel.config.identity.alias or "")
    key = K.build(repo, number)
    from swarmly.state import approvals as approvals_mod
    try:
        approved = approvals_mod.is_approved(store, repo, int(number))
    except Exception:                              # noqa: BLE001 - unknown fails closed
        approved = False
    if not approved:
        inherit = getattr(channel, "_pr_inherits_issue_approval", None)
        if callable(inherit):
            try:
                found = inherit(store, repo, int(number), event.chat_id, event.thread_id)
                if inspect.isawaitable(found):
                    found = await found
                approved = bool(found)
            except Exception:                      # noqa: BLE001 - unknown fails closed
                approved = False
    if not approved:
        return False, (f"⚠️ {_label(repo, number)} not started: "
                       f"not approved by the admin.")
    rec = store.read(key)
    client = github_client(channel)
    if isinstance(rec, dict):
        if await record_ended(channel, store, rec, repo, number, client=client):
            await end_record(channel, store, repo, number, reason="item or PR closed")
            rec = None
    prs = await _open_prs(channel, store, repo, number, record=rec, client=client)
    same_topic = bool(isinstance(rec, dict) and event.thread_id is not None
                      and rec.get("topic") == int(event.thread_id))
    blocking = [pr for pr in prs
                if not _is_me(pr_author(pr, channel,
                                        fallback=str((rec or {}).get("agent") or "")),
                              channel)]
    if blocking:
        return False, block_line(channel, repo, number,
                                 rec=rec if isinstance(rec, dict) else None,
                                 prs=blocking)
    if isinstance(rec, dict) and _same(channel, rec.get("agent"), me) and same_topic:
        return True, ""
    if isinstance(rec, dict):
        if _same(channel, rec.get("agent"), me):
            if any(_is_me(pr_author(pr, channel, fallback=rec.get("agent")), channel)
                   for pr in prs):
                return True, ""                    # fixes by the PR's own author
            return False, block_line(channel, repo, number, rec=rec, prs=prs, same_bot=True)
        if _frozen_or_offline(channel, str(rec.get("agent") or "")):
            return await _guarded_claim(channel, event, store, repo, number, prs=prs)
        if _reassigned(channel, store, repo, number, str(rec.get("agent") or ""), me):
            await _tell_stop(channel, rec, repo, number, new_agent=me)
            return await _guarded_claim(channel, event, store, repo, number, prs=prs)
        return False, block_line(channel, repo, number, rec=rec, prs=prs)
    other = _developer_elsewhere(channel, store, repo, number, me)
    if other is not None:
        return False, block_line(channel, repo, number, rec=other, prs=prs)
    return await _guarded_claim(channel, event, store, repo, number, prs=prs)


async def _has_open_pr_by_other(channel: Any, store: Any,
                               items: Iterable[Tuple[str, int]]) -> bool:
    """Whether any of *items* has an open PR owned by another bot (#1079)."""
    client = github_client(channel)
    for repo, number in items:
        rec = store.read(K.build(repo, number))
        rec_dict = rec if isinstance(rec, dict) else None
        prs = await _open_prs(channel, store, repo, number, record=rec_dict, client=client)
        for pr in prs or ():
            whose = pr_author(pr, channel,
                              fallback=str((rec_dict or {}).get("agent") or ""))
            if not _is_me(whose, channel):
                return True
    return False


def _sender_alias(channel: Any, event: Any) -> str:
    """The peer bot that sent *event*, or "" when it was not a peer bot."""
    if not getattr(event, "author_is_bot", False):
        return ""
    raw = str(getattr(event, "author_username", "") or "").strip().lstrip("@")
    if not raw:
        return ""
    alias = _alias_for(channel, raw)
    if _is_me(alias, channel):
        return ""
    peers = getattr(channel.config, "peers", {}) or {}
    for name in peers:
        if _norm(name) == _norm(alias):
            return str(name)
    for name, target in peers.items():
        if _norm(target) == _norm(raw) or _norm(name) == _norm(raw):
            return str(name)
    return ""


def _refusal_advice(notice: str) -> str:
    body = notice.lower()
    if "not approved" in body:
        return "ask the admin to approve the item, then retry the hand-off."
    if "already building" in body or "open pr" in body:
        return ("wait for that build or reassign the item; if you wanted review or QA, "
                "ask the reviewer directly.")
    if "home has not placed" in body:
        return "place it in a topic first (a plan or ROUTE line), then retry."
    if "waits for" in body or "places it after" in body or "depends on" in body:
        return "wait for the dependency or update the plan, then retry."
    if "could not" in body or "failed" in body:
        return "retry the hand-off once the shared store is readable."
    return "fix the cause and retry the hand-off; the hand-off stays open."


async def _wake_sender(channel: Any, event: Any, notice: str) -> None:
    """Wake the peer bot whose hand-off was refused, once, at refusal time (#1079).

    The notice itself is an answer-shaped post; without this the sender was not woken when
    its request was refused and waited for a timer or a person. The same repeated request
    maps to the same key, so an unchanged retry does not loop the sender.
    """
    sender = _sender_alias(channel, event)
    if not sender:
        return
    peers = getattr(channel.config, "peers", {}) or {}
    handle = str(peers.get(sender) or getattr(event, "author_username", "") or sender)
    handle = handle.strip().lstrip("@")
    if not handle:
        return
    request = str(getattr(event, "text", "") or "").strip()
    key = (int(getattr(event, "chat_id", 0) or 0), getattr(event, "thread_id", None),
           _norm(sender), hashlib.sha256(request.encode("utf-8")).hexdigest(), notice)
    seen = getattr(channel, "_refusal_wakes", None)
    if not isinstance(seen, dict):
        seen = {}
        channel._refusal_wakes = seen
    if key in seen:
        logger.info("build: repeated unchanged request from %s not woken twice", sender)
        return
    seen[key] = _wall_now(channel)
    while len(seen) > 256:
        seen.pop(next(iter(seen)))
    from swarmly.telegram.speaker import strip_speaker_prefix
    reason = strip_speaker_prefix(notice.strip())
    reason = re.sub(r"^(?:⚠️|❌|⛔)\s*", "", reason).rstrip(" .")
    text = (f"Your request was refused — {reason}. "
            f"Next: {_refusal_advice(notice)} (@{handle})")
    send = getattr(channel, "send", None)
    if not callable(send):
        return
    try:
        await send(text, chat_id=event.chat_id, thread_id=event.thread_id)
    except Exception:                              # noqa: BLE001 - a wake never fails a turn
        logger.warning("build: could not wake %s after a refusal", sender, exc_info=True)


async def start_gate(channel: Any, event: Any) -> bool:
    """Before a developer turn starts: check, record, and say why if it must not start."""
    items = build_items_for_turn(channel, event)
    if not items:
        return True
    link = getattr(channel, "state_link", None)
    store = getattr(link, "store", None)
    if store is None or not getattr(store, "ready", False):
        return True
    if not all(callable(getattr(store, name, None))
               for name in ("read", "write", "version")):
        return True                                # a minimal test double, no build store
    try:
        await store.refresh()
    except Exception:                              # noqa: BLE001 - unreadable store: old path
        logger.warning("build: store refresh failed before a start", exc_info=True)
        return True
    if getattr(event, "_build_unclear", False):
        try:
            if await _has_open_pr_by_other(channel, store, items):
                logger.info("build: unclear role on another bot's open PR: starting as reviewer")
                return True
        except Exception:                          # noqa: BLE001 - unknown keeps the old path
            logger.debug("build: open-PR check for an unclear request failed", exc_info=True)
    claimed: List[Tuple[str, int]] = []
    for repo, number in items:
        try:
            ok, notice = await _claim_one(channel, event, store, repo, number)
        except Exception:                          # noqa: BLE001 - never start on a crash
            logger.warning("build: start check failed for %s#%s", repo, number,
                           exc_info=True)
            ok, notice = False, (f"⚠️ {_label(repo, number)} not started: "
                                 f"the build check failed.")
        if not ok:
            for prev_repo, prev_number in claimed:
                await end_record(channel, store, prev_repo, prev_number,
                                 reason="another item in this turn was refused")
            if notice:
                await _notice(channel, event.chat_id, event.thread_id, notice)
                await _wake_sender(channel, event, notice)
            return False
        claimed.append((repo, number))
    event.__dict__["_build_items"] = list(items)
    return True


def sync_turns(channel: Any) -> int:
    """Cancel running turns whose build record no longer names this bot (reassigned/ended)."""
    mapping = getattr(channel, "_turn_builds", None)
    if not mapping:
        return 0
    link = getattr(channel, "state_link", None)
    store = getattr(link, "store", None)
    if store is None or not getattr(store, "ready", False):
        return 0
    me = channel.config.identity.alias
    stopped = 0
    for task, items in list(mapping.items()):
        if task.done():
            mapping.pop(task, None)
            continue
        for repo, number in items:
            rec = store.read(K.build(repo, number))
            if not isinstance(rec, dict) or not _same(channel, rec.get("agent"), me):
                channel._stopping_turns.add(task)
                task.cancel()
                stopped += 1
                logger.info("build: stopped %s's turn: it no longer builds %s#%s",
                            channel.config.identity.alias, repo, number)
                break
    return stopped


async def after_lines(channel: Any, store: Any, chat_id: Any, thread_id: Optional[int],
                      lines: List[Any], done: List[Any], topic: Any, *,
                      by: str = "", repo_default: str = "",
                      before_rows: Optional[List[Dict[str, Any]]] = None) -> None:
    """Apply build-record changes for accepted registry lines (#1067/#1138)."""
    from swarmly.state.links import (AssignLine, PhaseLine, UnassignLine, UnlinkLine)
    links = list(getattr(topic, "links", None) or ())
    if not links and isinstance(topic, dict):
        links = list(topic.get("links") or ())
    rows = []
    for link in links:
        if isinstance(link, dict):
            rows.append(link)
        elif hasattr(link, "to_dict"):
            rows.append(link.to_dict())
    repo_default = str(repo_default or "")
    for row in rows:
        if not repo_default and str(row.get("provider") or "") == "github":
            found = _link_item(row)
            if found:
                repo_default = found[0]
                break
    for line, said in zip(lines, done[:len(lines)] if done else []):
        if isinstance(said, str) and said.startswith("refused:"):
            continue
        item = None
        if isinstance(line, PhaseLine):
            item = _resolve_ref(line.ref, rows, repo_default)
            if item is not None and str(line.phase).lower() in ("blocked", "done"):
                rec = store.read(K.build(*item))
                await end_record(channel, store, item[0], item[1], reason="phase " + line.phase)
                if isinstance(rec, dict):
                    await _notice(channel, chat_id, thread_id,
                                  f"Order for {_label(*item)}: stop building — "
                                  f"{rec.get('agent')} sees its phase is {line.phase}.")
        elif isinstance(line, AssignLine) and str(line.role).lower() == "developer":
            item = _resolve_ref(line.ref, rows, repo_default)
            if item is None:
                continue
            rec = store.read(K.build(*item))
            if not isinstance(rec, dict):
                continue
            new_agent = _alias_for(channel, str(line.agent or ""))
            if _same(channel, rec.get("agent"), new_agent):
                continue
            await _tell_stop(channel, rec, item[0], item[1], new_agent=new_agent)
            value = {
                "repo": item[0], "number": int(item[1]), "agent": new_agent,
                "chat": int(chat_id), "topic": int(thread_id) if thread_id is not None else None,
                "since": _wall_now(channel), "claim": uuid.uuid4().hex[:12],
            }
            if rec.get("pr"):
                value["pr"] = str(rec["pr"])
            try:
                await store.refresh()
                result = await store.write(K.build(*item), value)
                if getattr(result, "applied", False):
                    logger.info("build: reassigned %s#%s from %s to %s",
                                item[0], item[1], rec.get("agent"), new_agent)
            except Exception:                      # noqa: BLE001
                logger.warning("build: could not move the record for %s#%s",
                               item[0], item[1], exc_info=True)
        elif isinstance(line, UnassignLine) and str(line.role or "").lower() in (
                "", "developer"):
            item = _resolve_ref(line.ref, rows, repo_default)
            if item is None:
                continue
            rec = store.read(K.build(*item))
            if not isinstance(rec, dict):
                continue
            if not _same(channel, rec.get("agent"), _alias_for(channel, str(line.agent or ""))):
                continue
            await end_record(channel, store, item[0], item[1],
                             reason="unassigned " + str(line.agent or "developer"))
            await _notice(channel, chat_id, thread_id,
                          f"Order for {_label(*item)}: stop building — "
                          f"{line.agent} was unassigned.")
        elif isinstance(line, UnlinkLine):
            item = _resolve_ref(line.ref, list(before_rows or rows), repo_default)
            if item is None:
                continue
            rec = store.read(K.build(*item))
            if await end_record(channel, store, item[0], item[1], reason="unlinked"):
                await _notice(channel, chat_id, thread_id,
                              f"Order for {_label(*item)}: stop building — "
                              "the item was unlinked from this topic.")
            elif isinstance(rec, dict):
                await _notice(channel, chat_id, thread_id,
                              f"Order for {_label(*item)}: stop building — "
                              "the item was unlinked from this topic.")
    sync_turns(channel)


async def end_for_ref(channel: Any, store: Any, chat_id: Any, thread_id: Optional[int],
                      topic: Any, ref: str, phase: str) -> None:
    """End the build record for a phase change made through ``/phase``."""
    if str(phase or "").lower() not in ("blocked", "done"):
        return
    rows = []
    for link in getattr(topic, "links", None) or ():
        rows.append(link.to_dict() if hasattr(link, "to_dict") else dict(link))
    repo_default = ""
    for link in rows:
        found = _link_item(link)
        if found:
            repo_default = found[0]
            break
    item = _resolve_ref(ref, rows, repo_default)
    if item is None:
        return
    rec = store.read(K.build(*item))
    await end_record(channel, store, item[0], item[1], reason="phase " + phase)
    if isinstance(rec, dict):
        await _notice(channel, chat_id, thread_id,
                      f"Order for {_label(*item)}: stop building — "
                      f"{rec.get('agent')} sees its phase is {phase}.")


async def hand_back(channel: Any, store: Any, *, agent: str, chat_id: Any,
                    thread_id: Optional[int], reason: str = "handed back") -> int:
    """A bot was unlinked/removed: end its build records here, tell it to stop, stop its turn."""
    ended = 0
    topic_items: Set[Tuple[str, int]] = set()
    if thread_id is not None:
        data = store.read(K.topic(int(thread_id))) or {}
        for link in data.get("links") or ():
            if isinstance(link, dict):
                item = _link_item(link)
                if item is not None:
                    topic_items.add(item)
    for key in list(store.keys(K.BUILD_PREFIX)):
        parsed = K.build_of(key)
        if parsed is None:
            continue
        rec = store.read(key)
        if not isinstance(rec, dict) or not _same(channel, rec.get("agent"), agent):
            continue
        same_topic = rec.get("topic") == (int(thread_id) if thread_id is not None else None)
        if not same_topic and parsed not in topic_items:
            continue
        if rec.get("chat") not in (None, int(chat_id)):
            continue
        label = _label(*parsed)
        if await end_record(channel, store, parsed[0], parsed[1], reason=reason):
            ended += 1
        await _notice(channel, chat_id, thread_id,
                      f"Order for {label}: stop building — {agent} is removed "
                      f"({reason}).")
    sync_turns(channel)
    return ended


async def settle_github(channel: Any, store: Any, client: Any,
                        known: Optional[Dict[Tuple[str, int], str]] = None) -> int:
    """End build records whose item or PR GitHub reports merged/closed (#1067)."""
    states = dict(known or {})
    ended = 0
    for key in list(store.keys(K.BUILD_PREFIX)):
        parsed = K.build_of(key)
        if parsed is None:
            continue
        rec = store.read(key) or {}
        item = (parsed[0].lower(), int(parsed[1]))
        state = states.get(item)
        if state is None:
            state = await _gh_state(client, item[0], item[1])
        done = state in ("closed", "merged")
        if not done and rec.get("pr"):
            match = _PR_URL.search(str(rec.get("pr") or ""))
            if match:
                pr_state = states.get((item[0], int(match.group(1)))) \
                    or await _gh_state(client, item[0], int(match.group(1)))
                done = pr_state in ("closed", "merged")
        if done and await end_record(channel, store, item[0], item[1], reason="github"):
            ended += 1
    if ended:
        sync_turns(channel)
    return ended


def records_in_topic(store: Any, chat_id: Any, thread_id: Optional[int]
                     ) -> List[Dict[str, Any]]:
    """Build records whose bot is building in this topic (even with no LINK line)."""
    if store is None or not getattr(store, "ready", False) or thread_id is None:
        return []
    out: List[Dict[str, Any]] = []
    for key in store.keys(K.BUILD_PREFIX):
        if K.build_of(key) is None:
            continue
        rec = store.read(key)
        if not isinstance(rec, dict) or rec.get("topic") != int(thread_id):
            continue
        chat = rec.get("chat")
        if chat is not None and int(chat) != int(chat_id):
            continue
        out.append(rec)
    return out


def describe_record(rec: Dict[str, Any]) -> str:
    repo = str(rec.get("repo") or "").strip()
    number = rec.get("number")
    agent = str(rec.get("agent") or "?").strip()
    label = f"{repo}#{number}" if repo else f"#{number}"
    when = ""
    since = rec.get("since")
    if isinstance(since, (int, float)) and not isinstance(since, bool) and since > 0:
        try:
            when = time.strftime("%H:%M UTC", time.gmtime(float(since)))
        except (TypeError, ValueError, OSError):
            when = ""
    return f"{label} by {agent}" + (f" since {when}" if when else "")
