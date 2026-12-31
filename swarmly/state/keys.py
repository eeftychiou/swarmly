"""Store keys and their single writer (``docs/design/topic-registry.md`` §1b, rule 1).

Every key has exactly one kind of writer, so two bots never write the same value and a merge
is a union. The fold applies these rules on *read*, not only on write: a line written by a bot
that does not own the key is ignored by every reader, so a buggy or old bot cannot change a
value it does not own, whatever it posts.

=========================  =====================================================
key                        only writer
=========================  =====================================================
``lease``                  any bot may claim; the fold picks one winner per term
``lease/<key>``            any bot may claim; the key's compare-and-set picks one winner
``governance/approvals``   any bot that saw the admin's ``/approve`` command
``project/<key>``          any bot that executes an admin ``/project`` command
``accounts/<id>``          any bot that executes an admin ``/account`` command
``prices/<id>@<from>``     any bot that executes an admin ``/price`` command
``topic/<id>``             the lease holder of the current term
``topic/<id>/standin``     the lease holder of the current term (#981)
``topic/<id>/standin-history`` the lease holder (ended home-card stand-in periods, #1080)
``transport/<id>``         the lease holder of the current term (#981, queued event)
``owed``                   the lease holder of the current term
``topic/<id>/agent/<a>``   agent ``<a>``'s own transport
``agent/<a>/<anything>``   agent ``<a>``'s own transport
``probe/<a>/<anything>``   agent ``<a>`` (shadow-mode heartbeats, store tests)
``release/<event>``        any bot recording the admin's signed quarantine release (#676)
``schedule/<id>``          the lease holder of the current term
``approval/<repo>#<n>``     any bot recording the admin's approval of a GitHub item (#967)
``approval-request/<repo>#<n>`` the lease holder (one transport-owned request per PR and head, #1091)
``approval-seen/<alias>/<repo>#<n>@<head>`` that agent's own transport (a card message it saw, #1091)
``approval-wake/<alias>/<repo>#<n>@<head>`` that agent's own transport (one merge-wake claim, #1003)
``approval-wake-request/<alias>/<repo>#<n>@<head>`` that agent's own transport (card owner asks the coordinator, #1003)
``approval-legacy``         any bot recording the pre-upgrade link snapshot (#971)
``build/<repo>#<n>``        any bot recording who is building an item (#1067)
``held-handoff/<alias>/<id>`` the authoring bot's held hand-off for a refused line (#1057)
``held-closed/<alias>/<id>``  the lease holder closing another bot's held hand-off (#1062)
``waiting/<repo>#<n>``      any bot recording an approved item waiting for a topic (#980)
``message/<alias>/<id>``    that agent's own transport (a home/topic message, #982)
``receipt/<alias>/<id>``    that agent's own transport (delivery receipt, #982)
``handover/<repo>#<n>``     any bot recording a handover note (#982)
``handover-request/<repo>#<n>`` any bot recording a pending handover request (#982)
``loop/<repo>#<n>``         any bot recording home/topic exchange progress (#982)
``report/<repo>#<n>``       any bot recording a topic's report (#982)
``request/<alias>/<id>``    that agent's own transport (a request the lease holder applies)
``request-acks``            the lease holder of the current term (requests already applied)
``route/<repo>#<n>``        the lease holder of the current term (a pending ROUTE request, #983)
``route-answer/<repo>#<n>`` any bot recording the home coordinator's ROUTE answer (#983)
``route-ask/<alias>/<id>``  that agent's own transport (it asked home for this route, #983)
``filed/<repo>#<n>``        any bot recording a FILED origin after the GitHub author check (#983)
``home-card/<id>``          any bot recording a home approval card's owner and decisions (#983)
``home-card-superseded/<alias>/<id>`` that agent's own transport (a card it superseded, #983)
``home-card-issued/<alias>/<id>`` that agent's own transport (a card it issued as successor, #983)
``plan/<repo>#<n>``         any bot updating the one plan record for an item (#1069)
``placement/<repo>#<n>/<topic>`` any bot recording an admin placement request (#1069)
``memory-inbox/<key>``       any bot recording a project lesson candidate (#1116)
=========================  =====================================================
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

LEASE = "lease"
OWED = "owed"
GOVERNANCE_APPROVALS = "governance/approvals"
APPROVAL_PREFIX = "approval/"
APPROVAL_REQUEST_PREFIX = "approval-request/"
APPROVAL_SEEN_PREFIX = "approval-seen/"
APPROVAL_WAKE_PREFIX = "approval-wake/"
APPROVAL_WAKE_REQUEST_PREFIX = "approval-wake-request/"
APPROVAL_LEGACY = "approval-legacy"
BUILD_PREFIX = "build/"
HELD_HANDOFF_PREFIX = "held-handoff/"
HELD_CLOSED_PREFIX = "held-closed/"
WAITING_PREFIX = "waiting/"
ADMIN_INBOX = "admin_inbox"
REQUEST_PREFIX = "request/"
REQUEST_ACKS = "request-acks"
SCHEDULE_PREFIX = "schedule/"
TRANSPORT_PREFIX = "transport/"
MESSAGE_PREFIX = "message/"
RECEIPT_PREFIX = "receipt/"
HANDOVER_PREFIX = "handover/"
HANDOVER_REQUEST_PREFIX = "handover-request/"
LOOP_PREFIX = "loop/"
REPORT_PREFIX = "report/"
ROUTE_PREFIX = "route/"
ROUTE_ANSWER_PREFIX = "route-answer/"
ROUTE_ASK_PREFIX = "route-ask/"
FILED_PREFIX = "filed/"
HOME_CARD_PREFIX = "home-card/"
HOME_CARD_SUPERSEDED_PREFIX = "home-card-superseded/"
HOME_CARD_ISSUED_PREFIX = "home-card-issued/"
HOME_ACTION_PREFIX = "home-action/"
HOME_ACTION_ACKS = "home-action-acks"
PLAN_PREFIX = "plan/"
PLACEMENT_PREFIX = "placement/"
MEMORY_INBOX_PREFIX = "memory-inbox/"

_TOPIC = re.compile(r"^topic/(-?\d+)$")
_TOPIC_COORDINATOR = re.compile(r"^topic/(-?\d+)/coordinator\Z")
_TOPIC_STANDIN = re.compile(r"^topic/(-?\d+)/standin\Z")
_TOPIC_STANDIN_HISTORY = re.compile(r"^topic/(-?\d+)/standin-history\Z")
_TOPIC_AGENT = re.compile(r"^topic/(-?\d+)/agent/([A-Za-z0-9_.-]+)$")
_AGENT = re.compile(r"^agent/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_PROBE = re.compile(r"^probe/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_PROJECT = re.compile(r"^project/([A-Za-z0-9_.-]+)$")
_ACCOUNT = re.compile(r"^accounts/([A-Za-z0-9_.-]+)$")
_PRICE = re.compile(r"^prices/([A-Za-z0-9_./-]+)@(\d{4}-\d{2}-\d{2})$")
_LEASE_KEY = re.compile(r"^lease/([A-Za-z0-9_.-]+)$")
_QUARANTINE = re.compile(r"^quarantine/([A-Za-z0-9_.-]+)$")
_QUARANTINE_RELEASE = re.compile(r"^release/([A-Za-z0-9_.:-]+)$")
_APPROVAL = re.compile(r"^approval/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
_APPROVAL_REQUEST = re.compile(
    r"^approval-request/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_APPROVAL_SEEN = re.compile(
    r"^approval-seen/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)"
    r"@([0-9a-f]{7,40})\Z")
_APPROVAL_WAKE = re.compile(
    r"^approval-wake/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)@([0-9a-f]{7,40})\Z")
_APPROVAL_WAKE_REQUEST = re.compile(
    r"^approval-wake-request/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)@([0-9a-f]{7,40})\Z")
_WAITING = re.compile(r"^waiting/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
_BUILD = re.compile(r"^build/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_HELD_HANDOFF = re.compile(
    r"^held-handoff/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]{1,64})\Z")
_HELD_CLOSED = re.compile(
    r"^held-closed/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]{1,64})\Z")
_REQUEST = re.compile(r"^request/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_SCHEDULE = re.compile(r"^schedule/([A-Za-z0-9_.-]{1,64})\Z")
_TRANSPORT = re.compile(r"^transport/([A-Za-z0-9_.-]{1,64})\Z")
_MESSAGE = re.compile(r"^message/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]{1,64})\Z")
_RECEIPT = re.compile(r"^receipt/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]{1,64})\Z")
_HANDOVER = re.compile(r"^handover/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_HANDOVER_REQUEST = re.compile(r"^handover-request/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_LOOP = re.compile(r"^loop/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_REPORT = re.compile(r"^report/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_ROUTE = re.compile(r"^route/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_ROUTE_ANSWER = re.compile(r"^route-answer/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_ROUTE_ASK = re.compile(r"^route-ask/([A-Za-z0-9_.-]+)/([A-Za-z0-9_-]{1,64})\Z")
_FILED = re.compile(r"^filed/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_HOME_CARD = re.compile(r"^home-card/([A-Za-z0-9_-]{1,64})\Z")
_HOME_ACTION = re.compile(r"^home-action/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\Z")
_HOME_CARD_SUPERSEDED = re.compile(
    r"^home-card-superseded/([A-Za-z0-9_.-]+)/([A-Za-z0-9_-]{1,64})\Z")
_HOME_CARD_ISSUED = re.compile(
    r"^home-card-issued/([A-Za-z0-9_.-]+)/([A-Za-z0-9_-]{1,64})\Z")
_PLAN = re.compile(r"^plan/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\Z")
_PLACEMENT = re.compile(
    r"^placement/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)/(\d+)\Z")
_MEMORY_INBOX = re.compile(r"^memory-inbox/([A-Za-z0-9_.-]+)\Z")

#: What ``owner`` returns for a key the lease holder writes.
HOLDER = "@lease-holder"
#: ... and for the lease itself.
ANYONE = "@anyone"


class KeyError_(ValueError):
    """A key that matches no pattern."""


def norm(alias: str) -> str:
    return str(alias or "").strip().lower()


def topic(topic_id: int) -> str:
    return f"topic/{int(topic_id)}"


def topic_agent(topic_id: int, alias: str) -> str:
    return f"topic/{int(topic_id)}/agent/{norm(alias)}"


def topic_coordinator(topic_id: int) -> str:
    """An explicit coordinator for an orphan topic (#981), admin-written."""
    return f"topic/{int(topic_id)}/coordinator"


def coordinator_of(key: str) -> Optional[int]:
    """The topic id for ``topic/<id>/coordinator``, else None."""
    found = _TOPIC_COORDINATOR.match(str(key or ""))
    return int(found.group(1)) if found else None


def topic_standin(topic_id: int) -> str:
    """The recorded coordinator stand-in for one topic (#981), holder-only."""
    return f"topic/{int(topic_id)}/standin"


def standin_of(key: str) -> Optional[int]:
    """The topic id for ``topic/<id>/standin``, else None."""
    found = _TOPIC_STANDIN.match(str(key or ""))
    return int(found.group(1)) if found else None


def topic_standin_history(topic_id: int) -> str:
    """Ended stand-in periods for one topic (#1080), holder-only."""
    return f"topic/{int(topic_id)}/standin-history"


def standin_history_of(key: str) -> Optional[int]:
    """The topic id for ``topic/<id>/standin-history``, else None."""
    found = _TOPIC_STANDIN_HISTORY.match(str(key or ""))
    return int(found.group(1)) if found else None


def agent(alias: str, part: str) -> str:
    return f"agent/{norm(alias)}/{part}"


def probe(alias: str, part: str) -> str:
    return f"probe/{norm(alias)}/{part}"


def approval(repo: str, number: int) -> str:
    """One GitHub item's admin approval record (#967): ``approval/owner/repo#N``."""
    return f"{APPROVAL_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def approval_of(key: str) -> Optional[Tuple[str, int]]:
    """``(repo, number)`` for an ``approval/<owner>/<repo>#<n>`` key, else None."""
    found = _APPROVAL.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def _wake_key(prefix: str, alias: str, repo: str, number: int, head: str) -> str:
    return (f"{prefix}{norm(alias)}/{str(repo or '').strip().lower()}#{int(number)}"
            f"@{str(head or '').strip().lower()}")


def approval_wake(alias: str, repo: str, number: int, head: str) -> str:
    """The coordinator's own one-merge-wake claim (#1003)."""
    return _wake_key(APPROVAL_WAKE_PREFIX, alias, repo, number, head)


def approval_wake_of(key: str) -> Optional[Tuple[str, str, int, str]]:
    """``(alias, repo, number, head)`` for an ``approval-wake/...`` key, else None."""
    found = _APPROVAL_WAKE.match(str(key or ""))
    return ((found.group(1).lower(), found.group(2).lower(), int(found.group(3)),
             found.group(4)) if found else None)


def approval_wake_request(alias: str, repo: str, number: int, head: str) -> str:
    """A card owner's request to its topic coordinator to start the one wake (#1003)."""
    return _wake_key(APPROVAL_WAKE_REQUEST_PREFIX, alias, repo, number, head)


def approval_wake_request_of(key: str) -> Optional[Tuple[str, str, int, str]]:
    """``(alias, repo, number, head)`` for an ``approval-wake-request/...`` key, else None."""
    found = _APPROVAL_WAKE_REQUEST.match(str(key or ""))
    return ((found.group(1).lower(), found.group(2).lower(), int(found.group(3)),
             found.group(4)) if found else None)


def approval_request(repo: str, number: int) -> str:
    """One transport-owned approval request for a PR (#1091): holder-written."""
    return (f"{APPROVAL_REQUEST_PREFIX}{str(repo or '').strip().lower()}"
            f"#{int(number)}")


def approval_request_of(key: str) -> Optional[Tuple[str, int]]:
    """``(repo, number)`` for an ``approval-request/<repo>#<n>`` key, else None."""
    found = _APPROVAL_REQUEST.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def approval_seen(alias: str, repo: str, number: int, head: str) -> str:
    """A transport's own record of approval-card messages it saw (#1091)."""
    return (f"{APPROVAL_SEEN_PREFIX}{norm(alias)}/{str(repo or '').strip().lower()}"
            f"#{int(number)}@{str(head or '').strip().lower()}")


def approval_seen_of(key: str) -> Optional[Tuple[str, str, int, str]]:
    """``(alias, repo, number, head)`` for an ``approval-seen/...`` key, else None."""
    found = _APPROVAL_SEEN.match(str(key or ""))
    return ((found.group(1).lower(), found.group(2).lower(), int(found.group(3)),
             found.group(4)) if found else None)


def waiting(repo: str, number: int) -> str:
    """An approved item waiting for a topic (#980): ``waiting/owner/repo#N``."""
    return f"{WAITING_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def waiting_of(key: str) -> Optional[Tuple[str, int]]:
    """``(repo, number)`` for a ``waiting/<repo>#<n>`` key, else None."""
    found = _WAITING.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def build(repo: str, number: int) -> str:
    """Who is building an item (#1067): ``build/owner/repo#N``, any bot may claim."""
    return f"{BUILD_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def build_of(key: str) -> Optional[Tuple[str, int]]:
    """``(repo, number)`` for a ``build/<repo>#<n>`` key, else None."""
    found = _BUILD.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def held_handoff(alias: str, hold_id: str) -> str:
    """An authoring bot's held hand-off for a refused line (#1057)."""
    return (f"{HELD_HANDOFF_PREFIX}{norm(alias)}/"
            f"{str(hold_id or '').strip()}")


def held_handoff_of(key: str) -> Optional[Tuple[str, str]]:
    """``(alias, id)`` for a ``held-handoff/<alias>/<id>`` key, else None."""
    found = _HELD_HANDOFF.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def held_closed(alias: str, hold_id: str) -> str:
    """A tombstone closing another bot's held hand-off (#1062); the lease holder writes it."""
    return f"{HELD_CLOSED_PREFIX}{norm(alias)}/{str(hold_id or '').strip()}"


def request(alias: str, request_id: str) -> str:
    """A non-lease coordinator's request: ``request/<alias>/<id>``, owned by that bot."""
    return f"{REQUEST_PREFIX}{norm(alias)}/{str(request_id or '').strip()}"


def request_of(key: str) -> Optional[Tuple[str, str]]:
    """``(alias, request_id)`` for a ``request/<alias>/<id>`` key, else None."""
    found = _REQUEST.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def project(key: str) -> str:
    return f"project/{str(key or '').strip()}"


def memory_inbox(key: str) -> str:
    """A project's lesson inbox (#1116): any bot may record a pending candidate."""
    return f"{MEMORY_INBOX_PREFIX}{str(key or '').strip()}"


def memory_inbox_of(key: str) -> Optional[str]:
    """Project key for a ``memory-inbox/<key>`` store key, else None."""
    found = _MEMORY_INBOX.match(str(key or ''))
    return found.group(1) if found else None


def account(account_id: str) -> str:
    """A billing account's store key: ``accounts/<id>`` (§7.3)."""
    return f"accounts/{str(account_id or '').strip()}"


def account_of(key: str) -> Optional[str]:
    """Account id for an ``accounts/<id>`` store key, else None."""
    found = _ACCOUNT.match(str(key or ""))
    return found.group(1) if found else None


def price(price_id: str, valid_from: str) -> str:
    """One price row's store key: ``prices/<id>@<valid_from>`` (§7.3)."""
    return f"prices/{str(price_id or '').strip()}@{str(valid_from or '').strip()}"


def price_of(key: str) -> Optional[Tuple[str, str]]:
    """``(price id, valid_from)`` for a ``prices/<id>@<YYYY-MM-DD>`` store key, else None."""
    found = _PRICE.match(str(key or ""))
    return (found.group(1), found.group(2)) if found else None


def message(sender: str, message_id: str) -> str:
    """A home/topic message, owned by its sender (#982)."""
    return f"{MESSAGE_PREFIX}{norm(sender)}/{str(message_id or '').strip()}"


def message_of(key: str) -> Optional[Tuple[str, str]]:
    """``(sender, message_id)`` for ``message/<alias>/<id>``, else None."""
    found = _MESSAGE.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def receipt(receiver: str, message_id: str) -> str:
    """A delivery receipt, owned by the receiver that ran the turn (#982)."""
    return f"{RECEIPT_PREFIX}{norm(receiver)}/{str(message_id or '').strip()}"


def receipt_of(key: str) -> Optional[Tuple[str, str]]:
    """``(receiver, message_id)`` for ``receipt/<alias>/<id>``, else None."""
    found = _RECEIPT.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def handover(repo: str, number: int) -> str:
    """A stored handover note for a GitHub issue (#982)."""
    return f"{HANDOVER_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def handover_of(key: str) -> Optional[Tuple[str, int]]:
    found = _HANDOVER.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def handover_request(repo: str, number: int) -> str:
    """A pending handover request for an issue, with its deadline (#982)."""
    return f"{HANDOVER_REQUEST_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def handover_request_of(key: str) -> Optional[Tuple[str, int]]:
    found = _HANDOVER_REQUEST.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def issue_loop(repo: str, number: int) -> str:
    """The exchange counter and progress fingerprint for an issue (#982)."""
    return f"{LOOP_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def issue_loop_of(key: str) -> Optional[Tuple[str, int]]:
    found = _LOOP.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def issue_report(repo: str, number: int) -> str:
    """The latest topic report for an issue (#982)."""
    return f"{REPORT_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def issue_report_of(key: str) -> Optional[Tuple[str, int]]:
    found = _REPORT.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None



def route(repo: str, number: int) -> str:
    """A pending ROUTE request for an issue (#983), written by the lease holder."""
    return f"{ROUTE_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def route_of(key: str) -> Optional[Tuple[str, int]]:
    found = _ROUTE.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def route_answer(repo: str, number: int) -> str:
    """The home coordinator's recorded ROUTE answer for an issue (#983)."""
    return f"{ROUTE_ANSWER_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def route_answer_of(key: str) -> Optional[Tuple[str, int]]:
    found = _ROUTE_ANSWER.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def route_ask(alias: str, request_id: str) -> str:
    """A bot's own record that it asked home about one ROUTE request (#983)."""
    return f"{ROUTE_ASK_PREFIX}{norm(alias)}/{str(request_id or '').strip()}"


def route_ask_of(key: str) -> Optional[Tuple[str, str]]:
    found = _ROUTE_ASK.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def filed(repo: str, number: int) -> str:
    """The topic an issue was filed from (#983), after the GitHub author check."""
    return f"{FILED_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def filed_of(key: str) -> Optional[Tuple[str, int]]:
    found = _FILED.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def home_card(card_id: str) -> str:
    """The shared record of a home approval card (#983)."""
    return f"{HOME_CARD_PREFIX}{str(card_id or '').strip()}"


def home_action(alias: str, action_id: str) -> str:
    """A non-holder home coordinator's archive/restore request: owned by that bot."""
    return f"{HOME_ACTION_PREFIX}{norm(alias)}/{str(action_id or '').strip()}"


def home_action_of(key: str) -> Optional[Tuple[str, str]]:
    found = _HOME_ACTION.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def home_card_of(key: str) -> Optional[str]:
    found = _HOME_CARD.match(str(key or ""))
    return found.group(1) if found else None


def home_card_superseded(alias: str, card_id: str) -> str:
    """A bot's own record that it superseded a home approval card (#983)."""
    return f"{HOME_CARD_SUPERSEDED_PREFIX}{norm(alias)}/{str(card_id or '').strip()}"


def home_card_superseded_of(key: str) -> Optional[Tuple[str, str]]:
    found = _HOME_CARD_SUPERSEDED.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None

def home_card_issued(alias: str, card_id: str) -> str:
    """A bot's own proof that it issued a successor home approval card (#983)."""
    return f"{HOME_CARD_ISSUED_PREFIX}{norm(alias)}/{str(card_id or '').strip()}"


def home_card_issued_of(key: str) -> Optional[Tuple[str, str]]:
    found = _HOME_CARD_ISSUED.match(str(key or ""))
    return (found.group(1).lower(), found.group(2)) if found else None


def plan(repo: str, number: int) -> str:
    """The one joint plan record for a tracking issue or item (#1069)."""
    return f"{PLAN_PREFIX}{str(repo or '').strip().lower()}#{int(number)}"


def plan_of(key: str) -> Optional[Tuple[str, int]]:
    found = _PLAN.match(str(key or ""))
    return (found.group(1).lower(), int(found.group(2))) if found else None


def placement(repo: str, number: int, thread_id: int) -> str:
    """An admin request to place an item in a topic (#1069)."""
    return (f"{PLACEMENT_PREFIX}{str(repo or '').strip().lower()}#{int(number)}/"
            f"{int(thread_id)}")


def placement_of(key: str) -> Optional[Tuple[str, int, int]]:
    found = _PLACEMENT.match(str(key or ""))
    return ((found.group(1).lower(), int(found.group(2)), int(found.group(3)))
            if found else None)

def transport_event(event_id: str) -> str:
    """A transport/GitHub event queued for a topic's coordinator (#981), holder-only."""
    return f"{TRANSPORT_PREFIX}{str(event_id or '').strip()}"


def transport_event_of(key: str) -> Optional[str]:
    """Event id for a ``transport/<id>`` store key, else None."""
    found = _TRANSPORT.match(str(key or ""))
    return found.group(1) if found else None


def schedule(schedule_id: str) -> str:
    """One admin schedule's record key: ``schedule/<id>`` (the lease holder writes it)."""
    return f"{SCHEDULE_PREFIX}{str(schedule_id or '').strip()}"


def schedule_of(key: str) -> Optional[str]:
    """Schedule id for a ``schedule/<id>`` store key, else None."""
    found = _SCHEDULE.match(str(key or ""))
    return found.group(1) if found else None


def lease(key: str) -> str:
    """A project's lease key: ``lease/<key>``, any bot may claim it (#642)."""
    return f"lease/{str(key or '').strip()}"


def lease_of(key: str) -> Optional[str]:
    """Project key for a ``lease/<key>`` store key, else None."""
    found = _LEASE_KEY.match(str(key or ""))
    return found.group(1) if found else None


def quarantine(alias: str) -> str:
    """The swarm-wide quarantine record for *alias* (any bot may write it; evidence-bound)."""
    return f"quarantine/{norm(alias)}"


def quarantined_alias(key: str) -> Optional[str]:
    """Alias for a ``quarantine/<alias>`` store key, else None."""
    found = _QUARANTINE.match(str(key or ""))
    return found.group(1) if found else None


def quarantine_release(event: str) -> str:
    """The shared admin-signed release record for quarantine *event* (#676)."""
    return f"release/{str(event or '').strip()}"


def release_event(key: str) -> Optional[str]:
    """Event id for a ``release/<event>`` store key, else None."""
    found = _QUARANTINE_RELEASE.match(str(key or ""))
    return found.group(1) if found else None


def project_of(key: str) -> Optional[str]:
    """Project key for a ``project/<key>`` store key, else None."""
    found = _PROJECT.match(str(key or ""))
    return found.group(1) if found else None


def owner(key: str) -> str:
    """``HOLDER``, ``ANYONE`` or the (lower-case) alias that alone may write ``key``."""
    if key in (LEASE, GOVERNANCE_APPROVALS, APPROVAL_LEGACY) or _PROJECT.match(key) \
            or _ACCOUNT.match(key) or _PRICE.match(key) \
            or _LEASE_KEY.match(key) or _QUARANTINE.match(key) \
            or _QUARANTINE_RELEASE.match(key) or _APPROVAL.match(key) \
            or _WAITING.match(key) or _BUILD.match(key) \
            or _TOPIC_COORDINATOR.match(key) \
            or _HANDOVER.match(key) or _HANDOVER_REQUEST.match(key) \
            or _LOOP.match(key) or _REPORT.match(key) \
            or _ROUTE_ANSWER.match(key) or _FILED.match(key) \
            or _HOME_CARD.match(key) or _PLAN.match(key) \
            or _PLACEMENT.match(key) or _MEMORY_INBOX.match(key):
        return ANYONE
    if key in (OWED, ADMIN_INBOX, REQUEST_ACKS, HOME_ACTION_ACKS) or _TOPIC.match(key) \
            or _SCHEDULE.match(key) or _TOPIC_STANDIN.match(key) \
            or _TOPIC_STANDIN_HISTORY.match(key) \
            or _TRANSPORT.match(key) or _ROUTE.match(key) \
            or _APPROVAL_REQUEST.match(key) \
            or _HELD_CLOSED.match(key):
        return HOLDER
    for pattern, group in ((_REQUEST, 1), (_HELD_HANDOFF, 1), (_ROUTE_ASK, 1),
                           (_HOME_ACTION, 1),
                           (_HOME_CARD_SUPERSEDED, 1),
                           (_HOME_CARD_ISSUED, 1), (_APPROVAL_SEEN, 1),
                           (_APPROVAL_WAKE, 1),
                           (_APPROVAL_WAKE_REQUEST, 1), (_TOPIC_AGENT, 2), (_MESSAGE, 1),
                           (_RECEIPT, 1), (_AGENT, 1), (_PROBE, 1)):
        found = pattern.match(key)
        if found:
            return norm(found.group(group))
    raise KeyError_(f"unknown store key {key!r}")


def valid(key: str) -> bool:
    try:
        owner(key)
    except KeyError_:
        return False
    return True


def may_write(key: str, writer: str, holder: Optional[str]) -> bool:
    """Whether ``writer`` may write ``key`` while ``holder`` holds the lease (None: nobody)."""
    who = owner(key)
    if who == ANYONE:
        return True
    if who == HOLDER:
        return holder is not None and norm(writer) == norm(holder)
    return norm(writer) == who


def topic_of(key: str) -> Optional[Tuple[int, Optional[str]]]:
    """(topic id, agent or None) for a topic key, else None."""
    found = _TOPIC.match(key)
    if found:
        return int(found.group(1)), None
    found = _TOPIC_AGENT.match(key)
    if found:
        return int(found.group(1)), found.group(2)
    return None
