"""The approval card (#674): a protected-path request the admin answers with a button.

The offline guard refuses a push that changes protected paths and reports it on the drift
inbox; the transport turns that report into one card in the bot's topic. The card has to be
readable **without a commit id**: the branch, the commit subject, the files and why approval
is needed, plus the short head for the record. The Approve button binds the exact sha the
guard held, so a re-push needs a fresh card.

Pure rendering and bookkeeping: the channel posts the card, `PressPolicy` decides the press,
and `governance` stores the approval -- all three use this module's values.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Sequence, Tuple

#: The callback action the card's Approve button carries (wired through `control_press`).
ACTION = "approval"

#: How many changed protected files a card names before it says how many more.
SHOW_FILES = 5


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
        return str(self.head or "")[:7]

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}" if self.number else ""

    def bound(self) -> bool:
        """Whether the card can record an approval: a full commit sha is the one requirement."""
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


def render(request: Request) -> str:
    """The card body: branch, subject, files and why -- readable without a commit id."""
    where = (f"{request.repo}#{request.number}" if request.number
             else f"{request.repo} branch `{request.branch or '?'}`")
    lines = [f"🔐 Approval needed — {where}"]
    title = (request.title or request.subject or "").strip()
    if title:
        lines.append(f"“{title}”" + (f" — {request.author}" if request.author else ""))
    lines.append("Touches protected paths: " + _files(request.files) + ".")
    lines.append("Why: the push changes governance files, so it needs the admin's approval "
                 "for this exact commit.")
    record = f"Commit `{request.short}` on `{request.branch}`" if request.branch \
        else f"Commit `{request.short}`"
    lines.append(record + (f" — asked by {request.asked_by}" if request.asked_by else "") + ".")
    if not request.number:
        lines.append("No pull request for this branch yet: the approval binds this commit "
                     "itself (same commit pushed later keeps this card).")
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


def fallback_line(request: Request) -> str:
    """The literal line to paste when the button cannot be delivered (#674 criterion 6)."""
    if request.number:
        return f"/approve {request.repo}#{request.number} {request.short}"
    return (f"no button could be delivered for {request.repo} `{request.branch}`: the push "
            f"needs the admin on the host (there is no PR to /approve yet)")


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
