"""The approval card (#674): a protected-path request the admin answers with a button.

The offline guard refuses a push that changes protected paths and reports it on the drift
inbox; the transport turns that report into one card in the bot's topic. The card has to be
readable **without a commit id**: the branch, the commit subject, the files and why approval
is needed, plus the short head for the record.

Why protected-path merges are two-step: the bots' gates (review, Security, QA, CI) verify the
change, and the admin's sign-off on the exact head sha is recorded independently -- no bot can
approve a protected path alone. The card carries one decision pair, ✅ Approve and ✖️ Dismiss;
the View PR link is only there to open the PR for inspection. One tap on Approve is enough:
the card changes in place to "Approved. Takes effect in 15 seconds" with one Undo button, and
nothing is recorded until the window ends. Undo returns the card to open; a moved head, a
dismissal or a restart is re-checked before an approval is recorded (#1025).

Pure rendering and bookkeeping: the channel posts the card, `PressPolicy` decides the press,
and `governance` stores the approval -- all three use this module's values. A quarantine
release (#676) is a second request kind on the same card/button path: its press signs the
admin release record instead of recording a governance approval once the Undo window ends.
"""

from __future__ import annotations

import hashlib
import dataclasses
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: The callback action the card's Approve button carries (wired through `control_press`).
ACTION = "approval"

#: How many changed protected files a card names before it says how many more.
SHOW_FILES = 5

#: The decision pair, and the secondary link that only opens the PR for inspection.
APPROVE_LABEL = "\u2705 Approve"
DISMISS_LABEL = "\u2716\ufe0f Dismiss"
VIEW_LABEL = "\U0001f517 View PR on GitHub"
#: Kept as an alias for older callers; it is the secondary view link, never a decision.
OPEN_LABEL = VIEW_LABEL

#: The callback action for dismissing one card without approving it (#758).
DISMISS_ACTION = "approval_dismiss"

#: The callback action for taking back a one-tap approval inside its Undo window (#1025).
UNDO_ACTION = "approval_undo"
UNDO_LABEL = "↩️ Undo"

#: How long a one-tap approval waits before it is recorded or signed (#1025).
UNDO_SECONDS = 15.0

#: The words the card shows while the Undo window is open (#1025).
PENDING_TEXT = "Approved. Takes effect in 15 seconds"

#: A quarantine-release approval card (#676): the same Approve/Dismiss button path as a
#: protected-path card, but its press mints the admin-signed release record instead of a
#: protected-path approval.
RELEASE_KIND = "quarantine_release"


@dataclass(frozen=True)
class Request:
    """One protected-path push that needs the admin: what the card shows and binds."""

    repo: str
    head: str
    branch: str = ""
    subject: str = ""
    files: Tuple[str, ...] = ()
    #: The PR number, when one exists for the branch; 0 for a local-only push.
    number: int = 0
    title: str = ""
    author: str = ""
    asked_by: str = ""
    at: float = 0.0
    #: Empty for a protected-path approval; RELEASE_KIND for a quarantine release.
    kind: str = ""
    #: Quarantine event id / aliases for a release card (empty on a protected-path card).
    event: str = ""
    aliases: Tuple[str, ...] = ()
    #: True when GitHub reports the PR head conflicts with its base branch (#1028). The card
    #: then says so and offers no Approve button; the updated head gets its own card.
    conflict: bool = False
    #: #1091: why a shared request waits without offering Approve (mergeability unknown).
    wait_reason: str = ""

    @property
    def binding(self) -> str:
        """What an approval binds: the full commit, never a branch or a PR number (#674)."""
        return f"{self.repo.lower()}@{str(self.head).lower()}"

    @property
    def key(self) -> str:
        """The card's identity for one-live-card bookkeeping: the commit it binds.

        A same commit pushed again is the same card (updated in place, no second approval);
        any other sha is a different key and so a fresh card, and the earlier card is stale.
        """
        return hashlib.sha256(self.binding.encode("utf-8")).hexdigest()[:16]

    @property
    def short(self) -> str:
        if self.kind == RELEASE_KIND:
            return str(self.event or self.head or "")
        return str(self.head or "")[:7]

    @property
    def url(self) -> str:
        if self.kind == RELEASE_KIND:
            return ""
        return f"https://github.com/{self.repo}/pull/{self.number}" if self.number else ""

    def bound(self) -> bool:
        """Whether the card can record a decision: a commit sha, or a release event + aliases."""
        if self.kind == RELEASE_KIND:
            return bool(str(self.event or self.head or "").strip()
                        and tuple(self.aliases or ()))
        return len(str(self.head or "").strip()) >= 7


@dataclass
class Card:
    """A posted card: the request it was minted for and where the message lives."""

    request: Request
    chat_id: int = 0
    thread_id: Optional[int] = None
    message_id: Optional[int] = None
    posted_at: float = 0.0
    stale: bool = False
    dismissed: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.request.key

    def stale_for(self, head: str) -> bool:
        """Whether *head* is not the exact commit this card is bound to (#674).

        Comparison is on the full sha, prefix-tolerant only because a caller may pass a short
        one: a card minted for abc123 can be pressed while the head is abc123def..., but not
        after it moved to another commit.
        """
        mine = str(self.request.head or "").lower()
        theirs = str(head or "").lower()
        if not mine or not theirs:
            return False
        return not (theirs.startswith(mine) or mine.startswith(theirs))


def callback_key(repo: str, head: str) -> str:
    """The short, stable callback key for a card bound to ``repo@head`` (#674)."""
    return hashlib.sha256(f"{repo.lower()}@{str(head).lower()}".encode("utf-8")).hexdigest()[:16]


def release_request(event: str, aliases: Sequence[str], *, asked_by: str = "",
                    at: float = 0.0) -> Request:
    """A quarantine-release request on the same Approve/Dismiss card path (#676)."""
    names = tuple(sorted({str(alias).strip().lower() for alias in aliases or ()
                          if str(alias).strip()}))
    event_id = str(event or "").strip()
    return Request(repo="quarantine", head=event_id, kind=RELEASE_KIND, event=event_id,
                   aliases=names, asked_by=asked_by, at=at)


def render(request: Request, *, allow_approve: bool = True,
           missing: Optional[Sequence[str]] = None, ready: bool = False) -> str:
    """The card body: branch, subject, files and why -- readable without a commit id.

    *missing* and *ready* are the shared request's readiness (#1091): before every check is
    complete the card says what is still missing; once review, QA, Security and CI are done
    it says it is ready for the admin's approval.
    """
    if request.kind == RELEASE_KIND:
        names = ", ".join(f"`{alias}`" for alias in request.aliases) or "the quarantined bots"
        action_line = (
            f"{APPROVE_LABEL} approves this release; Undo is available for "
            f"{int(UNDO_SECONDS)} seconds. {DISMISS_LABEL} closes the card without releasing."
            if allow_approve else
            f"No admin signing key is configured for button release; {DISMISS_LABEL} closes "
            "the card without releasing.")
        return "\n".join([
            f"🔓 Quarantine release — event `{request.event or request.short}`",
            f"Releases: {names}.",
            "Why: a honeytoken or quarantine stop is lifted only by the admin; this card's "
            "approval signs the admin release record for this exact event and its aliases.",
            action_line,
            "Typed `/unquarantine@<bot> <code>` (local fallback) or "
            "`/approve release <event> <code>`."])
    from swarmly.github.monitor_text import safe_title
    branch = safe_title(request.branch) if request.branch else ""
    where = (f"{request.repo}#{request.number}" if request.number
             else f"{request.repo} branch `{branch or '?'}`")
    lines = [f"⚠️ Conflict — {where}" if request.conflict
             else f"🔐 Approval needed — {where}"]
    title = safe_title((request.title or request.subject or "").strip())
    if title:
        author = safe_title(request.author) if request.author else ""
        lines.append(f"“{title}”" + (f" — {author}" if author else ""))
    lines.append("Touches protected paths: " + _files(request.files) + ".")
    lines.append("Why: the push changes governance files; the bots' gates verify the change "
                 "and the admin's sign-off on this exact commit is separate, so no bot can "
                 "approve protected paths alone.")
    record = f"Commit `{request.short}` on `{branch}`" if branch \
        else f"Commit `{request.short}`"
    lines.append(record + (f" — asked by {request.asked_by}" if request.asked_by else "") + ".")
    if request.wait_reason:
        lines.append(f"⏳ Waiting: {request.wait_reason}.")
    if ready:
        lines.append("✅ Ready for your approval — review, QA, Security and CI are "
                     "complete for this head.")
    elif missing:
        lines.append("⏳ Still missing before ready: " + "; ".join(
            str(item) for item in missing) + ".")
    if request.conflict:
        lines.append("⚠️ This head conflicts with the base branch. Update the PR (rebase or "
                     "merge the base branch) and push; the updated head gets its own card. "
                     f"Approve is not offered for a conflicting head. {DISMISS_LABEL} closes "
                     "this card.")
    else:
        lines.append(f"{APPROVE_LABEL} approves this commit; Undo is available for "
                     f"{int(UNDO_SECONDS)} seconds. {DISMISS_LABEL} closes the card without "
                     "approving.")
    if request.number:
        lines.append("🔗 View PR only opens the PR on GitHub to inspect it; it records "
                     "nothing.")
    else:
        lines.append("No pull request for this commit yet: the approval binds the commit "
                     "itself (the same commit pushed later keeps this card).")
    return "\n".join(lines)


def _files(files: Sequence[str]) -> str:
    named = list(files)
    if not named:
        return "protected files"
    shown = ", ".join(f"`{path}`" for path in named[:SHOW_FILES])
    if len(named) > SHOW_FILES:
        shown += f" (+{len(named) - SHOW_FILES} more)"
    return shown


def callback_data(request: Request) -> str:
    """``ctl:approval:<16-hex key>`` for the Approve button: always inside Telegram's 64."""
    return f"ctl:{ACTION}:{callback_key(request.repo, request.head)}"


def parse_callback(data: str) -> Optional[str]:
    """The card key a callback names, or None when it is not an approval press."""
    prefix = f"ctl:{ACTION}:"
    text = str(data or "")
    return text[len(prefix):] or None if text.startswith(prefix) else None


def dismiss_callback_data(request: Request) -> str:
    """``ctl:approval_dismiss:<16-hex key>`` for the Dismiss button (#758)."""
    return f"ctl:{DISMISS_ACTION}:{callback_key(request.repo, request.head)}"


def parse_dismiss_callback(data: str) -> Optional[str]:
    """The card key a dismiss callback names, or None when it is not one."""
    prefix = f"ctl:{DISMISS_ACTION}:"
    text = str(data or "")
    return text[len(prefix):] or None if text.startswith(prefix) else None


def undo_callback_data(request: Request) -> str:
    """``ctl:approval_undo:<16-hex key>`` for the Undo button (#1025)."""
    return f"ctl:{UNDO_ACTION}:{callback_key(request.repo, request.head)}"


def parse_undo_callback(data: str) -> Optional[str]:
    """The card key an undo callback names, or None when it is not one."""
    prefix = f"ctl:{UNDO_ACTION}:"
    text = str(data or "")
    return text[len(prefix):] or None if text.startswith(prefix) else None


def confirm_code(card_key: str) -> str:
    """Legacy durable confirm code from the old two-tap approval card (#758, replaced #1025).

    Kept so an upgrade can refuse a stale typed confirm rather than parsing it as a control
    code; one-tap cards do not register it.
    """
    return f"ap{str(card_key or '').strip().lower()}"


def fallback_line(request: Request) -> str:
    """The literal line to paste when the button cannot be delivered (#674 criterion 6)."""
    if request.kind == RELEASE_KIND:
        return f"/approve release {request.event or request.short} <code>"
    if request.number:
        return f"/approve {request.repo}#{request.number} {request.short}"
    return (f"no button could be delivered for {request.repo} `{request.branch}`: this commit "
            f"has no PR yet, so there is nothing to /approve — open the PR and the card "
            f"returns (then `/approve {request.repo}#<N> {request.short}`)")


def request_from_report(data: Any) -> Optional[Request]:
    """A :class:`Request` from the guard's drift ``data``, or None when it is incomplete."""
    if not isinstance(data, dict):
        return None
    repo = str(data.get("repo") or "").strip()
    head = str(data.get("head") or "").strip()
    if not repo or not head:
        return None
    files = data.get("files")
    try:
        number = int(data.get("number") or 0)
    except (TypeError, ValueError):
        number = 0
    return Request(
        repo=repo, head=head, branch=str(data.get("branch") or ""),
        subject=str(data.get("subject") or ""), files=tuple(str(f) for f in files or ()),
        number=max(0, number), title=str(data.get("title") or ""),
        author=str(data.get("author") or ""), asked_by=str(data.get("asked_by") or ""),
        at=float(data.get("at") or 0.0))


def keyboard(request: Request, *, stale: bool = False,
             approved: bool = False, dismissed: bool = False,
             pending: bool = False, allow_approve: bool = True
             ) -> List[List[Dict[str, str]]]:
    """The card's buttons: the decision row and a secondary View PR link.

    Open cards offer Approve and Dismiss; a card whose one-tap approval is waiting out its
    Undo window offers one Undo button instead (#1025). The URL link to the PR sits on its
    own row below them so it does not read as a second choice (#758). A stale, approved or
    dismissed card loses its decision buttons but keeps the View PR link when there is one.
    A local-only request (no PR yet) has no link to open.
    """
    rows: List[List[Dict[str, str]]] = []
    if pending and not (stale or approved or dismissed):
        rows.append([{"text": UNDO_LABEL, "callback_data": undo_callback_data(request)}])
    elif not (stale or approved or dismissed):
        row: List[Dict[str, str]] = []
        if allow_approve and not request.conflict and not request.wait_reason:
            row.append({"text": APPROVE_LABEL, "callback_data": callback_data(request)})
        row.append({"text": DISMISS_LABEL, "callback_data": dismiss_callback_data(request)})
        rows.append(row)
    if request.number:
        rows.append([{"text": VIEW_LABEL, "url": request.url}])
    return rows


def summary(request: Request) -> str:
    """A one-line name for the request, used in answers and the list."""
    if request.kind == RELEASE_KIND:
        names = ", ".join(request.aliases) or "all aliases"
        return f"quarantine event `{request.event or request.short}` for {names}"
    where = (f"{request.repo}#{request.number}" if request.number
             else f"{request.repo} `{request.branch or '?'}`")
    return f"{where} at `{request.short}`"


def request_to_dict(request: Request) -> Dict[str, Any]:
    """The request as JSON-safe data, for the card file a restart reads."""
    row = dataclasses.asdict(request)
    row["files"] = list(request.files)
    row["aliases"] = list(request.aliases)
    return row


def request_from_dict(row: Any) -> Optional[Request]:
    """A :class:`Request` from :func:`request_to_dict`'s output, or None when incomplete."""
    if not isinstance(row, dict):
        return None
    try:
        return Request(
            repo=str(row.get("repo") or ""), head=str(row.get("head") or ""),
            branch=str(row.get("branch") or ""), subject=str(row.get("subject") or ""),
            files=tuple(str(f) for f in (row.get("files") or ())),
            number=max(0, int(row.get("number") or 0)),
            title=str(row.get("title") or ""), author=str(row.get("author") or ""),
            asked_by=str(row.get("asked_by") or ""), at=float(row.get("at") or 0.0),
            kind=str(row.get("kind") or ""), event=str(row.get("event") or ""),
            aliases=tuple(str(a) for a in (row.get("aliases") or ())),
            conflict=bool(row.get("conflict")),
            wait_reason=str(row.get("wait_reason") or ""))
    except (TypeError, ValueError):
        return None


def card_to_dict(card: Card) -> Dict[str, Any]:
    """The posted card as JSON-safe data: the request plus where the message lives."""
    return {"request": request_to_dict(card.request), "chat_id": int(card.chat_id or 0),
            "thread_id": card.thread_id, "message_id": card.message_id,
            "posted_at": float(card.posted_at or 0.0), "stale": bool(card.stale),
            "dismissed": bool(card.dismissed),
            "extra": dict(card.extra or {})}


def card_from_dict(row: Any) -> Optional[Card]:
    """A :class:`Card` from :func:`card_to_dict`'s output, or None when it is unusable."""
    if not isinstance(row, dict):
        return None
    request = request_from_dict(row.get("request"))
    if request is None or not request.repo or not request.head:
        return None
    thread = row.get("thread_id")
    message = row.get("message_id")
    try:
        return Card(
            request=request, chat_id=int(row.get("chat_id") or 0),
            thread_id=int(thread) if thread is not None else None,
            message_id=int(message) if message is not None else None,
            posted_at=float(row.get("posted_at") or 0.0), stale=bool(row.get("stale")),
            dismissed=bool(row.get("dismissed")),
            extra=dict(row.get("extra") or {}))
    except (TypeError, ValueError):
        return None
