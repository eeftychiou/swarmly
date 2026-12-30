"""Design-review gate for #1083.

The default routing is fixed by #1083: Claude's designs go to Antigravity, Antigravity's go
to Claude, and everyone else's go to both. Findings live as GitHub comments on the issue.
Until the required checker's findings are there, a developer cannot be assigned to the item
while its phase is ``design``.

This module only holds the pure matching rules. The transport applies them only when the
coordinator is a Claude adapter with ``/claude_reviews`` on (#1083 condition 2), and it reads
the issue author and comments from GitHub itself.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

from swarmly.state import keys as K


def norm(value: Any) -> str:
    """A GitHub login or bot name in the one form the alias map uses."""
    return K.norm(str(value or "").strip().lstrip("@"))


def match_author(author: Any, aliases: Mapping[str, str]) -> str:
    """The canonical alias for a GitHub comment/issue author, or ``""`` if unmatched.

    The author comes from GitHub's own field; comment text is never consulted.
    """
    if isinstance(author, Mapping):
        author = (author.get("login") or author.get("username")
                  or author.get("author") or "")
    key = norm(author)
    if not key:
        return ""
    return norm(aliases.get(key, ""))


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


def missing_checkers(required: Sequence[str], *, designer: str,
                     comments: Iterable[Any],
                     aliases: Mapping[str, str]) -> List[str]:
    """Required checkers with no finding comment authored by them on the issue.

    The author is GitHub's comment author mapped through the same alias map the merge gate
    uses. A signature or alias typed in the comment body never counts.
    """
    who = norm(designer)
    seen = set()
    for comment in comments or ():
        author = comment.get("author") if isinstance(comment, Mapping) \
            else getattr(comment, "author", "")
        canonical = match_author(author, aliases)
        if not canonical or canonical == who:
            continue
        seen.add(canonical)
    return [alias for alias in required if norm(alias) not in seen]
