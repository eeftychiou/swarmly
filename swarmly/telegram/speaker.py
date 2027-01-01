"""Fixed speaker and severity icons for transport messages (#1098).

A message's first icon says who is speaking: ``💬`` for a bot's own words from token space,
``⚙️`` for the transport. After ``⚙️`` comes how serious the message is: ``ℹ️`` information,
``📌`` an order, ``🔑`` a decision for the admin, ``⚠️`` a warning (work continues), or ``❌``
an error (something failed or was refused; the line names who deals with it). Machine lines
(``[A2A …]``) never change.

Recognition always accepts the old formats still in the history after the upgrade: the old
per-purpose emojis (``⚠️``, ``⛔``, ``↪``, ``⏳``, …) keep counting as transport notices.
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

MODEL_MARK = "💬"
TRANSPORT_MARK = "⚙️"
INFO, ORDER, DECISION, WARNING, ERROR = "info", "order", "decision", "warning", "error"
ICONS = {INFO: "ℹ️", ORDER: "📌", DECISION: "🔑", WARNING: "⚠️", ERROR: "❌"}
_ICON_TO_SEVERITY = {icon: name for name, icon in ICONS.items()}

#: The transport prefixes the old releases wrote. Kept for history recognition only.
OLD_NOTICE_PREFIXES = (
    "⚠️", "⛔", "↪", "❌", "🟢", "✅", "👀", "⏳", "♻️", "🧊", "▶", "⏸",
    "🍯", "ℹ️", "🔎", "📨", "⏹", "🔐", "🔓", "🎭", "✖️", "📋", "🧹",
    "📥", "🔄", "👋", "🙋", "▶️", "↻", "✏️", "⚑", "⏱", "[system]",
    "[status]",
)

#: The old emoji, its severity hint, and how it maps to the fixed set. Longest first so
#: ``⚠️`` is matched before a bare character.
_LEGACY: Tuple[Tuple[str, str], ...] = (
    ("⚠️", WARNING), ("⛔", ERROR), ("❌", ERROR), ("ℹ️", INFO), ("↪", INFO),
    ("↩", INFO), ("↳", INFO), ("🟢", INFO), ("✅", INFO), ("👀", INFO),
    ("⏳", INFO), ("♻️", INFO), ("🧊", INFO), ("▶", ORDER), ("⏸", ORDER),
    ("⏹", ORDER), ("🍯", ERROR), ("🔎", INFO), ("📨", INFO), ("📌", ORDER),
    ("🔐", DECISION), ("🔓", DECISION), ("🎭", INFO), ("✖️", INFO),
    ("📋", INFO), ("🧹", INFO), ("📥", INFO), ("🔄", INFO), ("👋", INFO),
    ("🙋", INFO), ("▶️", ORDER), ("↻", INFO), ("✏️", INFO), ("⚑", WARNING),
    ("⏱", INFO), ("↩️", INFO), ("🔗", INFO),
)

_SPEAKER_RE = re.compile(r"^⚙️\s*(ℹ️|📌|🔑|⚠️|❌)\s*")
_BANNER_RE = re.compile(r"^(?:\s*(?:\[[^\]\n]{1,40}\]|@\w+)[:,]?)+\s*")
_MACHINE_RE = re.compile(r"^\s*\[A2A\b")
_LEGACY_RE = re.compile(
    r"^(?P<icon>" + "|".join(re.escape(icon) for icon, _ in
                             sorted(_LEGACY, key=lambda pair: -len(pair[0])))
    + r")(?P<space>\s*)")
_LEGACY_SEVERITY = {icon: severity for icon, severity in _LEGACY}

#: Failure/refusal wording: these must use ❌, never ⚠️ or ⛔.
_FAILURE = re.compile(
    r"(?i)(?:"
    r"\bnot started:|\brefused\b|\bfailed\b|\bcould not\b|\bcouldn't\b|\bcan't\b|"
    r"\bcannot\b|\bnot allowed\b|\bnot approved\b|\bnot delivered\b|\bnot recorded\b|"
    r"\bunresolved\b|\binvalid\b|\bunavailable\b|\btoo many\b|"
    r"\bmalformed\b|\bmissing (?:required|field|argument|value|name|token|key|repo|repository|"
    r"issue|item|project|model|param|parameter|link)\b|\bnot found\b|\bnot linked\b|"
    r"\b(?:code|card|release card|confirmation) (?:is |has )?expired\b|"
    r"\bno longer (?:live|valid|available|open|linked|accepts?|usable|allowed|approve)\b|"
    r"\bisn't linked\b|\bnot assigned\b|\bnot in my peer list\b|\bonly the admin\b|"
    r"\bno signing key\b|\bnot valid\b|\bwas not recorded\b|\bnot carried\b|"
    r"\bdoes not match\b|\bdid not\b|\bskipped:|\bnot ready\b|\bnot a member\b|"
    r"\bnot in this\b|\bdoes not belong\b|\bnot carried out\b|\bcannot be\b|"
    r"\bhas no agents\b|\bnot running\b|\bnot a control\b|"
    r"\bnot mine\b|\bneeds the transport\b|\berror:|\btook no turn\b|"
    r"\bthere is no\b|\balready belongs to\b|\bno plan\b|\bnot run\b|"
    r"\bno work topic\b|\bisn’t\b|\bnot reach\b|\bnot placed\b|\bno role\b|"
    r"(?<![=@\w])unknown\b(?!=)|\binvalid\b|\btry again\b|"
    r"\bstate store conflict\b|\bno live lease holder\b|\bno owner\b|"
    r"\bnobody to nudge\b|\bnothing to pick\b|\bnot approved any more\b|"
    r"\bwrong (?:project|topic|item|role|command|target|folder|kind)\b|"
    r"\bnot in this project\b|\bunreadable\b|\bcouldn’t\b|\bdoes not exist\b|"
    r"\bcoordinator only\b|\bnot saved\b|\bnot yet on the bus\b|"
    r"\bnot answered\b|\bskipped this message\b)"
)
_ORDER_RE = re.compile(
    r"(?i)^(?:ROUTE\b|PLAN\b|ORDER\b|WAKE\b|Moved\b|Continued\b|Opened\b|Held\b|"
    r"Stopped\b|Released\b|Resumed\b|Paused\b|Every bot\b|The swarm\b|Stop building\b|"
    r"Assigned\b|Unassigned\b|Order for\b|Carry on with\b)"
)
#: Notices that are warnings even without an old emoji: work continues, but attention is owed.
_WARNING_RE = re.compile(r"(?i)^(?:Reminder:|Still paused|paused after)\b")
_DECISION_RE = re.compile(
    r"(?i)(?:^(?:Approval needed\b|Approval ready\b|Quarantine release\b|"
    r"Conflict —\b|Approve this\b)|"
    r"(?:^|\s)(?:#\d+\s*:\s*)?(?:approve new (?:issue|pr)\b|"
    r"approve protected-path push\b|ready for your approval\b)|"
    r"^(?:[\w.-]+\s+)?Admin action:)"
)
#: Foreign text (titles, topic names, quotes, bot-written reasons) ignored when guessing severity.
_FOREIGN_TEXT_RE = re.compile(
    r"(?im)^>.*$"
    r'|"[^"\n]*"'
    r"|“[^”\n]*”"
    r"|«[^»\n]*»"
    r"|`[^`\n]*`"
    r"|(?<!\w)'[^'\n]*'(?!\w)"
    r"|‘[^’\n]*’"
    r"|(?:,\s*|\s+—\s*|\s+)because\b[^\n]*"
    r"|(?:^|\s)Reason:\s*[^\n]*"
)
#: Words that already name who deals with an error.
_HANDLER = re.compile(
    r"(?i)\b(?:handled by\s+\S+|dealt with by\s+\S+|the admin\b|"
    r"admin (?:deals|decides|can|will|must|should)\b|"
    r"home (?:coordinator\s+)?(?:deals|decides|can|will|must|should)\b|"
    r"sent to home\b|"
    r"coordinator (?:deals|decides|will|can|must|should)\b)"
)


def severity_icon(severity: Optional[str]) -> str:
    return ICONS.get(str(severity or "").strip().lower(), ICONS[INFO])


def speaker_prefix(severity: Optional[str] = INFO) -> str:
    return f"{TRANSPORT_MARK} {severity_icon(severity)} "


def is_machine_text(text: str) -> bool:
    """A machine line between bots (``[A2A …]``) never gets a speaker icon."""
    return bool(_MACHINE_RE.match(str(text or "").lstrip(" \t")))


def strip_speaker_prefix(text: str) -> str:
    """Remove a leading ``⚙️ <severity>`` prefix, after an optional [alias]/@mention banner.

    The banner stays so callers can still read the sender; only the transport prefix is
    removed. Old prefixes stay untouched (history recognition).
    """
    text = str(text or "")
    match = _BANNER_RE.match(text)
    lead = match.group(0) if match else ""
    rest = text[len(lead):]
    stripped = _SPEAKER_RE.sub("", rest, count=1)
    if stripped != rest:
        return lead + stripped
    return text


def strip_legacy_prefix(text: str) -> Tuple[Optional[str], str]:
    """``(old_emoji, body)`` when *text* starts with a legacy transport emoji."""
    match = _LEGACY_RE.match(str(text or ""))
    if match is None:
        return None, str(text or "")
    return match.group("icon"), str(text or "")[match.end():]


def _strip_foreign_text(text: str) -> str:
    """Remove titles, topic names, quotes and bot-written reasons before word-guessing."""
    return _FOREIGN_TEXT_RE.sub(" ", str(text or "")).strip()


def _is_failure(text: str) -> bool:
    body = _strip_foreign_text(text)
    return bool(_FAILURE.search(body) or body.lower().startswith("usage:"))


def classify(text: str, *, severity: Optional[str] = None) -> str:
    """The severity of a transport message: explicit, its existing icon, or its words."""
    body = str(text or "")
    explicit = str(severity or "").strip().lower()
    if explicit in ICONS:
        return explicit
    current = _SPEAKER_RE.match(body)
    if current is not None:
        return _ICON_TO_SEVERITY.get(current.group(1), INFO)
    legacy, rest = strip_legacy_prefix(body.lstrip())
    if legacy is not None:
        hint = _LEGACY_SEVERITY.get(legacy, INFO)
        if hint == WARNING and _is_failure(rest):
            return ERROR
        return hint
    prose = _strip_foreign_text(body)
    if re.match(r"(?i)^Order for\b", prose):
        return ORDER
    if _is_failure(prose) or prose.lower().startswith("usage:"):
        return ERROR
    if _DECISION_RE.search(prose):
        return DECISION
    if _ORDER_RE.search(prose):
        return ORDER
    if _WARNING_RE.search(prose):
        return WARNING
    return INFO


#: New-format transport notices that are addressed to a bot and must still start its turn:
#: a quota failure told to the coordinator, a refusal wake back to the sender, a hand-off
#: reminder and a dashboard nudge. Old releases wrote these with a leading @mention and no
#: notice emoji; the fixed speaker icon now comes first, so they are recognised by their
#: words and the normal mention routing still decides who answers.
_ACTIONABLE_NOTICE = re.compile(
    r"(?i)(?:failed on quota on request"
    r"|your request was refused\s+—"
    r"|reminder: the hand-off above is still waiting"
    r"|carry on with #\d+ please)")


def normalise_failure_lines(body: str, *, handler: Optional[str] = None) -> str:
    """Inner lines that are refusals/failures use ❌, never ⚠️ or ⛔."""
    lines = []
    for line in str(body or "").splitlines():
        stripped = line.lstrip()
        for icon in ("⚠️", "⛔"):
            if stripped.startswith(icon):
                rest = stripped[len(icon):].lstrip()
                if icon == "⛔" or _is_failure(rest):
                    if handler and not _HANDLER.search(rest):
                        rest = rest.rstrip()
                        if not rest.endswith((".", "!", "?", "…")):
                            rest += "."
                        rest += f" Handled by {handler}."
                    line = line[: len(line) - len(stripped)] + "❌ " + rest
                break
        lines.append(line)
    return "\n".join(lines)


def decorate(text: str, *, severity: Optional[str] = None, handler: str = "home",
             enabled: bool = True) -> str:
    """Return *text* with the fixed speaker/severity icons; unchanged machine lines.

    ``enabled=False`` (a project's ``speaker_icons`` switch off) returns *text* exactly as
    it was written, restoring the old formats. An error/refusal line that does not name who
    deals with it gets ``Handled by <handler>.`` appended.
    """
    raw = str(text or "")
    if not enabled:
        return raw
    if is_machine_text(raw):
        return raw
    body = raw
    existing = _SPEAKER_RE.match(body)
    if existing is not None:
        body = body[existing.end():]
    else:
        legacy, rest = strip_legacy_prefix(body)
        if legacy is not None:
            body = rest
    chosen = classify(raw, severity=severity)
    body = normalise_failure_lines(body.strip(), handler=handler)
    if chosen == ERROR and not _HANDLER.search(body):
        body = body.rstrip()
        if not body.endswith((".", "!", "?", "…")):
            body += "."
        body = f"{body} Handled by {handler}."
    return speaker_prefix(chosen) + body


def is_transport_notice(text: str) -> bool:
    """Whether *text* is a transport notice in the new or an old format.

    The banner and leading @mentions are ignored, as are the new fixed icons. Used for
    keeping notices out of catch-up and for reading history written before the upgrade.
    """
    raw = str(text or "").strip()
    if not raw:
        return False
    match = _BANNER_RE.match(raw)
    prose = raw[match.end():] if match else raw
    if _SPEAKER_RE.match(prose):
        return True
    return prose.startswith(OLD_NOTICE_PREFIXES) or prose.startswith("[A2A")


def notice_prose(text: str) -> str:
    """The words of a notice without its banner/mentions and fixed transport prefix."""
    raw = str(text or "").strip()
    match = _BANNER_RE.match(raw)
    prose = raw[match.end():] if match else raw
    return _SPEAKER_RE.sub("", prose, count=1)


def is_actionable_notice(text: str) -> bool:
    """Whether a new-format transport notice is an addressed, actionable one (#1098)."""
    raw = str(text or "").strip()
    if not raw.startswith(TRANSPORT_MARK):
        return False
    return bool(_ACTIONABLE_NOTICE.search(notice_prose(raw)))
