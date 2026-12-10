"""Which roles one bot may hold in one project (dashboard v2 §6.1, slice 4.4, #608).

The compatibility table is symmetric and mirrors §6.1: **only ``coordinator`` + ``developer``
is forbidden** -- the coordinator merges, so it would merge the code it wrote. Every other
pair is allowed. The table's ``✓*`` marks (a developer who also reviews, does security review
or QA) are allowed as *standing* roles; "never review your own PR" is a per-PR governance
rule, not a role-assignment rule, and is not enforced here.

Slice 5.8 (role coverage) reuses this table; keep the matrix here, not in the channel.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

#: The roles a project member may hold, in the design's order (§6.1).
ROLES: Tuple[str, ...] = (
    "coordinator", "architect", "developer", "reviewer", "security-reviewer", "qa-tester",
    "researcher",
)

#: Allowed co-holders per role. Read it by row: the entry for a role lists every *other* role
#: it may be held with. The table is symmetric, and repeating a role is always allowed (the
#: normalizer drops duplicates before this is consulted).
COMPATIBILITY: Dict[str, FrozenSet[str]] = {
    "coordinator": frozenset({"architect", "reviewer", "security-reviewer", "qa-tester",
                              "researcher"}),
    "architect": frozenset({"coordinator", "developer", "reviewer", "security-reviewer",
                            "qa-tester", "researcher"}),
    "developer": frozenset({"architect", "reviewer", "security-reviewer", "qa-tester",
                            "researcher"}),
    "reviewer": frozenset({"coordinator", "architect", "developer", "security-reviewer",
                           "qa-tester", "researcher"}),
    "security-reviewer": frozenset({"coordinator", "architect", "developer", "reviewer",
                                    "qa-tester", "researcher"}),
    "qa-tester": frozenset({"coordinator", "architect", "developer", "reviewer",
                            "security-reviewer", "researcher"}),
    "researcher": frozenset({"coordinator", "architect", "developer", "reviewer",
                             "security-reviewer", "qa-tester"}),
}

#: Why a forbidden pair is forbidden, for the reply that refuses it.
FORBIDDEN_REASONS: Dict[FrozenSet[str], str] = {
    frozenset({"coordinator", "developer"}):
        "the coordinator merges, so it cannot also write the code it merges",
}


class UnknownRole(ValueError):
    """A role the design does not define; the reply names it and lists the real ones."""


def compatible(one: str, other: str) -> bool:
    """Whether one bot may hold *one* and *other* in the same project."""
    left = str(one or "").strip().lower()
    right = str(other or "").strip().lower()
    if not left or not right:
        return False
    if left == right:
        return True
    return right in COMPATIBILITY.get(left, frozenset())


def check_roles(roles: Sequence[str]) -> Optional[str]:
    """``None`` when the set is allowed, else a one-line reason naming the forbidden pair."""
    names = [str(role or "").strip().lower() for role in roles]
    names = [name for name in names if name]
    for index, one in enumerate(names):
        for other in names[index + 1:]:
            if compatible(one, other):
                continue
            why = FORBIDDEN_REASONS.get(frozenset({one, other}),
                                        "the role table does not allow them together")
            return f"{one} + {other} cannot be held together: {why}"
    return None


def normalize_roles(values: Iterable[str]) -> List[str]:
    """The role list as the record keeps it: lower case, in order, duplicates dropped.

    Accepts the command's spelling -- ``developer,qa-tester`` in one word, or a list of words
    -- and raises :class:`UnknownRole` for a name the design does not define.
    """
    roles: List[str] = []
    for raw in values:
        for part in str(raw or "").replace(",", " ").split():
            name = part.strip().lower()
            if not name:
                continue
            if name not in ROLES:
                raise UnknownRole(name)
            if name not in roles:
                roles.append(name)
    return roles
