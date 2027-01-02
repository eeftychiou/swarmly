"""The task-oriented user guide shipped inside the package (#831).

Every bot can reach it from any working folder: :func:`guide_path` resolves the markdown
file from the installed package, and every turn's brief names that path with the rule to
read the guide and cite the command. ``/help [words]`` searches the parsed entries.

The guide is markdown, one ``##`` heading per entry, with metadata lines:

    - Keywords: words, phrases
    - Commands: `/command ...`, `/other ...`
    - Internal: true          (never allowed in the shipped guide; the sync test fails)

It is kept in step with ``docs/telegram/COMMANDS.md`` and ``MENU_COMMANDS`` by
:func:`sync_problems` and ``tests/test_user_guide.py``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple

#: The package that holds the markdown guide (and therefore travels in the wheel).
PACKAGE = __name__
#: The guide file inside :data:`PACKAGE`.
GUIDE_NAME = "user-guide.md"
#: The rule every turn's brief carries beside the guide's absolute path.
GUIDE_RULE = ("for questions on how to use the swarm, read the guide and answer from it; "
              "cite the command")

_HEADING = re.compile(r"^##\s+(.+?)\s*#*\s*$")
_META = re.compile(r"^\s*[-*]\s*(Keywords|Commands|Internal)\s*:\s*(.*?)\s*$", re.IGNORECASE)
_BACKTICK = re.compile(r"`([^`]+)`")
_SLASH_COMMAND = re.compile(r"(?<![\w/.-])/([a-z][a-z0-9_]*)")
_STOPWORDS = frozenset({
    "a", "an", "the", "to", "for", "of", "how", "do", "i", "can", "my", "in", "on",
    "is", "it", "and", "or", "with", "what", "where", "use", "using", "about",
})


@dataclass(frozen=True)
class GuideEntry:
    """One task-oriented Q&A/how-to entry of the user guide."""

    title: str
    keywords: Tuple[str, ...] = ()
    commands: Tuple[str, ...] = ()
    body: str = ""
    source: str = ""
    internal: bool = False

    def command_names(self) -> set:
        """Every ``/command`` name named by this entry, metadata and body."""
        return command_names(" ".join(self.commands) + "\n" + self.body)


def _truthy(value: str) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "internal")


def parse_entries(text: str, *, source: str = "") -> List[GuideEntry]:
    """Parse markdown guide *text* into entries, one per ``##`` heading."""
    entries: List[GuideEntry] = []
    title: str = ""
    keywords: List[str] = []
    commands: List[str] = []
    body: List[str] = []
    internal = False

    def finish() -> None:
        if not title:
            return
        entries.append(GuideEntry(
            title=title, keywords=tuple(keywords), commands=tuple(commands),
            body="\n".join(body).strip(), source=source, internal=internal))

    for line in str(text or "").splitlines():
        heading = _HEADING.match(line)
        if heading:
            finish()
            title = heading.group(1).strip()
            keywords, commands, body, internal = [], [], [], False
            continue
        if not title:
            continue
        meta = _META.match(line)
        if meta:
            key, value = meta.group(1).lower(), meta.group(2)
            if key == "keywords":
                keywords = [part.strip().lower() for part in re.split(r"[,;]", value)
                            if part.strip()]
            elif key == "commands":
                commands = [part.strip() for part in _BACKTICK.findall(value) if part.strip()]
            elif key == "internal":
                internal = _truthy(value)
            continue
        body.append(line)
    finish()
    return entries


def guide_file():
    """The guide as an importlib.resources traversable (works from the wheel)."""
    return resources.files(PACKAGE).joinpath(GUIDE_NAME)


def guide_path() -> str:
    """The installed guide's absolute path, resolved from the package (never from cwd)."""
    file = guide_file()
    try:
        return str(Path(str(file)).resolve())
    except (OSError, TypeError, ValueError):
        return str(file)


def read_guide() -> str:
    """The shipped guide's markdown text."""
    return guide_file().read_text(encoding="utf-8")


def entries() -> List[GuideEntry]:
    """Every shipped guide entry, in document order."""
    return parse_entries(read_guide(), source=GUIDE_NAME)


def workspace_guide_path(workspace: Optional[str] = None) -> Optional[str]:
    """The repo copy of the guide inside *workspace*, if there is a readable one (#1152)."""
    if not workspace:
        return None
    candidate = (Path(str(workspace)).expanduser() / "swarmly" / "telegram"
                 / "guide" / GUIDE_NAME)
    return str(candidate.resolve()) if _readable_file(candidate) else None


def _readable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.R_OK)
    except OSError:
        return False


def _in_sandbox(path: Path, sandbox: Any) -> Optional[str]:
    """*path* as the sandbox sees it when it is mounted there, else None."""
    mapper = getattr(sandbox, "map_cwd", None)
    if callable(mapper):
        try:
            return str(mapper(str(path)))
        except Exception:                          # noqa: BLE001 - not mounted
            return None
    return None


def readable_guide_path(workspace: Optional[str] = None,
                        sandbox: Optional[Any] = None) -> Optional[str]:
    """The guide path a turn can read, or None when neither copy is reachable (#1152).

    A swarmly checkout in the turn's workspace carries its own copy, which the bot can read
    inside its folder; otherwise the installed package path is named only when the turn can
    reach it (no sandbox, or a folder the sandbox mounts, given as the container sees it).
    """
    candidates: List[Path] = []
    local = workspace_guide_path(workspace)
    if local is not None:
        candidates.append(Path(local))
    candidates.append(Path(guide_path()))
    for candidate in candidates:
        if not _readable_file(candidate):
            continue
        if sandbox is None:
            return str(candidate.resolve())
        mapped = _in_sandbox(candidate, sandbox)
        if mapped is not None:
            return mapped
    return None


def guide_line(workspace: Optional[str] = None,
               sandbox: Optional[Any] = None) -> str:
    """The one line every turn's brief carries: readable path and the read/cite rule.

    Empty when the guide path cannot be read from the turn's workspace/sandbox (#1152)."""
    path = readable_guide_path(workspace=workspace, sandbox=sandbox)
    if not path:
        return ""
    return f"Swarmly user guide: {path} — {GUIDE_RULE}."


_APPENDED_GUIDE = re.compile(
    r"\n\nSwarmly user guide: [^\n]* — " + re.escape(GUIDE_RULE) + r"\.\Z")


def strip_guide_line(text: str) -> str:
    """*text* without the trailing guide line the transport appends to a turn brief."""
    return _APPENDED_GUIDE.sub("", str(text or ""))


def command_names(text: str) -> set:
    """Every ``/command`` name named anywhere in *text*."""
    return {match.group(1) for match in _SLASH_COMMAND.finditer(str(text or ""))}


def help_reply(words: Sequence[str] = ()) -> str:
    """Answer ``/help [words]`` from the packaged guide, with matching entries' commands."""
    path = guide_path()
    pool = entries()
    query = " ".join(str(word).strip() for word in words if str(word).strip()).strip()
    lines = [f"Swarmly user guide: {path}"]
    if not query:
        # Bare /help is the entry index, one line per title: it stays a single message as the
        # guide grows, and /help <words> carries the matching commands.
        lines.append("Entries (use /help <words> for matching commands):")
        lines += [f"- {entry.title}" for entry in pool]
        return "\n".join(lines)
    tokens = [tok for tok in re.findall(r"[a-z0-9_-]+", query.lower())
              if tok and tok not in _STOPWORDS]
    if not tokens:
        tokens = re.findall(r"[a-z0-9_-]+", query.lower()) or [query.lower()]

    def searchable(entry: GuideEntry) -> str:
        return (entry.title + " " + " ".join(entry.keywords)).lower()

    scored = [(sum(tok in searchable(entry) for tok in tokens), entry) for entry in pool]
    matches = [entry for score, entry in scored if score == len(tokens)]
    if not matches:
        matches = [entry for score, entry in scored if score > 0]
    if not matches:
        lines.append(f"No guide entry matches '{query}'. Try /help projects, /help "
                     "topics, /help roles, /help monitor, /help settings or /help setup.")
        return "\n".join(lines)
    lines.append(f"Matches for '{query}':")
    for entry in matches:
        commands = entry.commands or ("(see the guide)",)
        lines.append(f"- {entry.title}: " + "; ".join(f"`{command}`" for command in commands))
    return "\n".join(lines)


def documented_commands(docs_text: str) -> set:
    """The command names documented in ``docs/telegram/COMMANDS.md``."""
    return set(re.findall(r"`/([a-z_]+)", str(docs_text or "")))


def sync_problems(guide_entries: Iterable[GuideEntry], guide_text: str,
                  docs_text: str, menu: Iterable[Tuple[str, str]]) -> List[str]:
    """Problems keeping the guide, the commands page and the / menu in step (#831)."""
    problems: List[str] = []
    written = documented_commands(docs_text)
    for name in sorted(command_names(guide_text) - written):
        problems.append(f"guide names /{name}, missing from docs/telegram/COMMANDS.md")
    covered = set()
    for entry in guide_entries:
        if entry.internal:
            problems.append(f"guide entry is marked internal: {entry.title}")
        covered |= entry.command_names()
    for name, _description in menu:
        if name not in covered:
            problems.append(f"menu command /{name} has no guide entry")
    return problems
