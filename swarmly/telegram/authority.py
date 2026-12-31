"""Who may command which control (dashboard v2 §4.2, issue #558).

One table of action → tier, one check :func:`may_command`, and a principal resolved from
how the message arrived. The design is explicit that the *sender* is the identity, never
``by=`` or a synthetic event: a CONTROL note carries ``by=<admin id>`` as free text, so it
is a record, not a grant.

Carriers differ:

* **Telegram** (a typed command, a press, or a CONTROL note in the group) has a Telegram
  ``author_id``; that is the principal. The admin is the configured ``admin_user_id`` and
  a post that carries ``sender_chat``/a forward/``via_bot`` is never the admin. A desk is
  the configured ``desk.user_id``. Everyone else is a peer or unknown.
* **Gitbus** (a note read from ``.agents/inbox/``) has only a sender alias, which any bot
  can write. It therefore gets tier 0 only, never more.

The coordinator keeps tier 0 only: until 3.1 it relayed the admin's presses for tiers 1 and
2, and 3.2 removed that row (the desk carries them now). A gitbus sender alias is
forgeable, so a note claiming the coordinator alias cannot be more than a stop.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any, Dict, Optional


class Tier(IntEnum):
    """The four authority tiers, from the safest direction down to the human only."""

    STOP = 0        # stop work: pause, stop turn, offline, freeze
    TUNE = 1        # change a setting: model, effort, parallel turns, roles
    RESTART = 2     # resume a pause/quota, restart, release a hold
    RELEASE = 3     # lift a security stop: the admin's own account and a fresh code


class PrincipalKind(str, Enum):
    ADMIN = "admin"
    DESK = "desk"
    COORDINATOR = "coordinator"
    PEER = "peer"
    QUARANTINED = "quarantined"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Principal:
    """Who is asking, resolved from the carrier rather than from what the note says."""

    kind: PrincipalKind
    alias: str = ""
    user_id: Optional[int] = None
    carrier: str = ""              # "telegram" | "gitbus"
    #: A transport-built event that happens to carry the admin's id is not a person.
    synthetic: bool = False


#: action -> tier. Every wireable control in :mod:`swarmly.telegram.control` is here;
#: ``bot.unquarantine`` is the 1.4 release command, listed now so the table has all tiers.
ACTION_TIERS: Dict[str, Tier] = {
    # tier 0 -- stopping is the safe direction, so a known peer may do it
    "bot.pause": Tier.STOP,
    "bot.stop_turn": Tier.STOP,
    "bot.offline": Tier.STOP,
    "swarm.pause_all": Tier.STOP,
    "swarm.hold": Tier.STOP,
    # tier 1 -- tune
    "bot.model": Tier.TUNE,
    "bot.effort": Tier.TUNE,
    "bot.parallel": Tier.TUNE,
    "bot.monitor_turns": Tier.TUNE,
    "bot.adopt_max_age_hours": Tier.TUNE,
    "bot.unreachable_checks": Tier.TUNE,
    "bot.max_age_days": Tier.TUNE,
    "bot.max_lifetime_wakes": Tier.TUNE,
    "bot.scratch_days": Tier.TUNE,
    "bot.stall_seconds": Tier.TUNE,
    "bot.claude_reviews": Tier.TUNE,
    "bot.review_model": Tier.TUNE,
    "bot.review_effort": Tier.TUNE,
    "bot.review_timeout_seconds": Tier.TUNE,
    "bot.settings": Tier.TUNE,
    "bot.cli": Tier.TUNE,
    "bot.memory": Tier.TUNE,
    "swarm.role": Tier.TUNE,
    "swarm.admit": Tier.TUNE,
    "swarm.remove": Tier.TUNE,
    "swarm.sync": Tier.TUNE,
    "swarm.cleanup": Tier.TUNE,
    "item.nudge": Tier.TUNE,
    "topic.new": Tier.TUNE,
    "project.monitor": Tier.TUNE,
    "project.home_coordination": Tier.TUNE,
    "project.clean_names": Tier.TUNE,
    "project.placement_guard": Tier.TUNE,
    "project.home_placement": Tier.TUNE,
    "project.speaker_icons": Tier.TUNE,
    "project.approval_queue": Tier.TUNE,
    "project.archive_after": Tier.TUNE,
    "project.effort_max": Tier.TUNE,
    "project.rules": Tier.TUNE,
    "project.memory": Tier.TUNE,
    "schedule.add": Tier.TUNE,
    "schedule.cancel": Tier.TUNE,
    # tier 2 -- resume/restart
    "bot.resume": Tier.RESTART,
    "bot.restart": Tier.RESTART,
    "swarm.release": Tier.RESTART,
    "swarm.lease": Tier.RESTART,
    "swarm.failback": Tier.RESTART,
    # tier 3 -- security release (1.4); only the admin's own account
    "bot.unquarantine": Tier.RELEASE,
    # #674: a protected-path approval widens what may land on main, so it is the admin's own
    # account too -- never a desk relay, a coordinator or a peer's note.
    "approval": Tier.RELEASE,
    # #758: dismissing the approval card is the admin's own card action too.
    "approval_dismiss": Tier.RELEASE,
    # #1025: undoing a pending one-tap approval is the admin's own card action too.
    "approval_undo": Tier.RELEASE,
}

_TIER_ALIASES = {"project.monitoring": "project.monitor",
                 "bot.monitor_turns_per_hour": "bot.monitor_turns"}


def tier_of(action: str) -> Optional[Tier]:
    """The tier of *action*, or None when this build does not know it."""
    name = str(action or "").strip()
    return ACTION_TIERS.get(_TIER_ALIASES.get(name, name))


def may_command(principal: Optional[Principal], action: str) -> bool:
    """Whether *principal* may carry out *action* under the table above."""
    if principal is None or principal.synthetic:
        return False
    if principal.kind in (PrincipalKind.QUARANTINED, PrincipalKind.UNKNOWN):
        return False
    tier = tier_of(action)
    if tier is None:
        return False
    if principal.kind is PrincipalKind.ADMIN:
        return True
    if principal.kind is PrincipalKind.DESK:
        return tier <= Tier.RESTART
    if principal.kind is PrincipalKind.COORDINATOR:
        # 3.2: the desk carries the admin's presses; a coordinator may only stop work.
        return tier == Tier.STOP
    if principal.kind is PrincipalKind.PEER:
        return tier == Tier.STOP
    return False


def admin_ingress(*, author_id: Any, admin_user_id: Any, author_is_bot: bool,
                  raw: Any = None, bot_account_post: bool = False) -> bool:
    """Whether this message is the admin's own person, not a post on someone's behalf.

    Reuses the transport's ``_bot_account_post`` shape: a bot account that wrote the post
    itself is not the admin, and ``sender_chat`` (anonymous admin or a channel), a forward,
    an automatic forward or ``via_bot`` never is either.
    """
    try:
        if author_id is None or admin_user_id is None:
            return False
        if int(author_id) != int(admin_user_id):
            return False
    except (TypeError, ValueError):
        return False
    if author_is_bot and bot_account_post:
        return False
    if raw is None:
        return True
    return not (
        getattr(raw, "sender_chat", None) is not None
        or getattr(raw, "is_automatic_forward", False)
        or getattr(raw, "forward_origin", None) is not None
        or getattr(raw, "forward_date", None) is not None
        or getattr(raw, "via_bot", None) is not None
    )


def telegram_principal(*, author_id: Any, author_username: Optional[str], config: Any,
                       coordinator_alias: str = "", admin_ingress: bool = False,
                       synthetic: bool = False, quarantined: bool = False) -> Principal:
    """Resolve a Telegram author to a principal (the carrier is Telegram by construction)."""
    if quarantined:
        return Principal(PrincipalKind.QUARANTINED, alias=str(author_username or ""),
                         user_id=_int_or_none(author_id), carrier="telegram")
    if synthetic:
        # A builder flag that carries the admin's id is not the admin: fail closed.
        return Principal(PrincipalKind.UNKNOWN, alias=str(author_username or ""),
                         user_id=_int_or_none(author_id), carrier="telegram",
                         synthetic=True)
    if admin_ingress:
        return Principal(PrincipalKind.ADMIN, alias="admin",
                         user_id=_int_or_none(author_id), carrier="telegram")
    desk_id = _desk_user_id(config)
    if desk_id is not None and _same_id(author_id, desk_id):
        return Principal(PrincipalKind.DESK, alias=str(author_username or "desk"),
                         user_id=_int_or_none(author_id), carrier="telegram")
    alias = _peer_alias(config, author_username, author_id)
    if alias:
        kind = (PrincipalKind.COORDINATOR
                if coordinator_alias and alias.lower() == str(coordinator_alias).strip().lower()
                else PrincipalKind.PEER)
        return Principal(kind, alias=alias, user_id=_int_or_none(author_id),
                         carrier="telegram")
    return Principal(PrincipalKind.UNKNOWN, alias=str(author_username or ""),
                     user_id=_int_or_none(author_id), carrier="telegram")


def gitbus_principal(*, sender_alias: str, config: Any, coordinator_alias: str = "",
                     handover: bool = False, quarantined: bool = False) -> Principal:
    """Resolve a gitbus sender alias. Any bot can write one, so the cap lives in the table."""
    alias = str(sender_alias or "").strip().lstrip("@")
    if quarantined:
        return Principal(PrincipalKind.QUARANTINED, alias=alias, carrier="gitbus")
    if not alias:
        return Principal(PrincipalKind.UNKNOWN, carrier="gitbus")
    if handover:
        # The channel checked that this is the lease's recorded holder (#154); it may have
        # yielded already, so it is no longer the live coordinator or even a peer alias.
        return Principal(PrincipalKind.COORDINATOR, alias=alias, carrier="gitbus")
    if coordinator_alias and alias.lower() == str(coordinator_alias).strip().lower():
        return Principal(PrincipalKind.COORDINATOR, alias=alias, carrier="gitbus")
    known = _peer_alias(config, alias, None)
    if not known:
        return Principal(PrincipalKind.UNKNOWN, alias=alias, carrier="gitbus")
    return Principal(PrincipalKind.PEER, alias=known, carrier="gitbus")


# -- small helpers, kept here so the tests can exercise the same rules ------------------

def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip()) if value is not None else None
    except (TypeError, ValueError):
        return None


def _same_id(first: Any, second: Any) -> bool:
    left, right = _int_or_none(first), _int_or_none(second)
    return left is not None and right is not None and left == right


def _desk_user_id(config: Any) -> Optional[int]:
    desk = getattr(config, "desk", None)
    return _int_or_none(getattr(desk, "user_id", None))


def _peer_alias(config: Any, username: Optional[str], user_id: Any) -> str:
    resolver = getattr(config, "peer_alias_for", None)
    if resolver is None:
        return ""
    try:
        return str(resolver(username, _int_or_none(user_id)) or "")
    except Exception:                              # noqa: BLE001 - a bad id is not a grant
        return ""
