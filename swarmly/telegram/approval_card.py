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
    def key(self) -> str:
        """The card's identity: one live card per PR, or per branch when there is no PR."""
        if self.number:
            return f"{self.repo.lower()}#{self.number}"
        return f"{self.repo.lower()}@{self.branch or self.head}"

    @property
    def short(self) -> str:
        return str(self.head or "")[:7]

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}" if self.number else ""

    def bound(self) -> bool:
        """Whether the card can record an approval: a PR is what `/approve` names today."""
        return bool(self.number)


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
        """Whether *head* (the PR's current head) is not the one this card was minted at."""
        return bool(head) and not str(head).lower().startswith(self.request.short.lower())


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
    if not request.bound():
        lines.append("No pull request for this branch yet: the approval binds this commit; "
                     "push again and a fresh card follows.")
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
    """``ctl:approval:<key>`` for the Approve button; the key is short enough for Telegram."""
    return f"ctl:{ACTION}:{request.key}"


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
