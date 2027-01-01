"""Design-review gate rules for #1083.

The default routing is fixed by #1083: Claude's designs go to Antigravity, Antigravity's go
to Claude, and everyone else's go to both. Findings live as GitHub comments on the issue.
Until the required checker's findings are there, a developer cannot be assigned to the item
while its phase is ``design``.

This module only holds the pure matching rules. The transport applies them only when the
requesting coordinator is a Claude adapter with ``/claude_reviews`` on (#1083 condition 2),
and it reads the issue comments from GitHub itself before taking the topic lock.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from swarmly.state import keys as K

#: The signature line a comment ends with, same shape the merge gate reads (#228).
_SIGNATURE = re.compile(r"(?m)^\s*(?:—|–|--)\s*([A-Za-z][\w.-]*)")


def norm(value: Any) -> str:
    """A GitHub login or bot name in the one form the alias map uses."""
    return K.norm(str(value or "").strip().lstrip("@"))


def match_author(author: Any, aliases: Mapping[str, str]) -> str:
    """The canonical alias for a GitHub author/signature, or ``""`` if unmatched."""
    if isinstance(author, Mapping):
        author = (author.get("login") or author.get("username")
                  or author.get("author") or "")
    key = norm(author)
    if not key:
        return ""
    return norm(aliases.get(key, ""))


def signer(body: Any) -> str:
    """The alias on the last ``— <alias>`` signature line of a comment, or ``""``."""
    found = _SIGNATURE.findall(str(body or ""))
    return found[-1] if found else ""


def timestamp(value: Any) -> Optional[float]:
    """A GitHub ISO-8601 timestamp as an epoch, or ``None`` when missing/unreadable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def checker_alias(kind: str, aliases: Mapping[str, str], own_alias: Any) -> str:
    """The canonical alias of a checker kind (``claude`` or ``antigravity``)."""
    own = match_author(own_alias, aliases) or norm(own_alias)
    if kind == "claude":
        return own
    if kind == "antigravity":
        for key, value in aliases.items():
            if norm(key) == "antigravity" and norm(value):
                return norm(value)
        for value in aliases.values():
            if "antigravity" in norm(value):
                return norm(value)
        return "antigravity"
    return ""


def bot_kind(alias: str, *, claude_alias: str = "",
             antigravity_alias: str = "") -> str:
    """Classify a canonical bot alias as ``claude``, ``antigravity`` or ``other``."""
    low = norm(alias)
    if not low:
        return "other"
    if claude_alias and low == norm(claude_alias):
        return "claude"
    if antigravity_alias and low == norm(antigravity_alias):
        return "antigravity"
    if "antigravity" in low:
        return "antigravity"
    if "claude" in low:
        return "claude"
    return "other"


def required_checkers(designer: str, *, claude_alias: str,
                      antigravity_alias: str) -> Tuple[str, ...]:
    """Canonical checker aliases required for a design by *designer*.

    The designer never counts as its own checker. When the routing requires both checkers,
    both are returned and both must have findings.
    """
    who = norm(designer)
    claude = norm(claude_alias)
    antigravity = norm(antigravity_alias)
    kind = bot_kind(who, claude_alias=claude, antigravity_alias=antigravity)
    if kind == "claude":
        wanted = [antigravity]
    elif kind == "antigravity":
        wanted = [claude]
    else:
        wanted = [claude, antigravity]
    out: List[str] = []
    for alias in wanted:
        if alias and alias != who and alias not in out:
            out.append(alias)
    return tuple(out)


def _comment_field(comment: Any, name: str, default: Any = "") -> Any:
    if isinstance(comment, Mapping):
        return comment.get(name, default)
    return getattr(comment, name, default)


def finding_alias(comment: Any, *, aliases: Mapping[str, str],
                  swarm_logins: Iterable[str]) -> str:
    """The canonical checker alias a comment counts as, or ``""``.

    A comment counts only when GitHub's comment author is one of the swarm's configured
    GitHub logins (all bots share one account) AND its last signature line names a bot
    through the merge-gate alias map. An outside author, a missing author, or a bare
    signature in a comment by an unmatched author counts for nothing.
    """
    author = norm(_comment_field(comment, "author", ""))
    trusted = {norm(login) for login in swarm_logins if norm(login)}
    if not author or not trusted or author not in trusted:
        return ""
    signed = signer(_comment_field(comment, "body", ""))
    if not signed:
        return ""
    return match_author(signed, aliases)


def missing_checkers(required: Sequence[str], *, designer: str,
                     comments: Iterable[Any],
                     aliases: Mapping[str, str],
                     since: Any = "",
                     swarm_logins: Iterable[str] = ()) -> List[str]:
    """Required checkers with no timely finding comment on the issue.

    Only comments created at or after *since* (the link's ``phase_at`` for ``design``) count;
    a missing/unreadable timestamp fails closed. The author is GitHub's comment author plus
    the signed alias, never text alone.
    """
    who = norm(designer)
    since_ts = timestamp(since) if str(since or "").strip() else None
    if str(since or "").strip() and since_ts is None:
        return list(required)                        # unreadable phase_at fails closed
    seen = set()
    for comment in comments or ():
        if since_ts is not None:
            made = timestamp(_comment_field(comment, "created_at", ""))
            if made is None or made < since_ts:
                continue
        canonical = finding_alias(comment, aliases=aliases,
                                  swarm_logins=swarm_logins)
        if not canonical or canonical == who:
            continue
        seen.add(canonical)
    return [alias for alias in required if norm(alias) not in seen]
