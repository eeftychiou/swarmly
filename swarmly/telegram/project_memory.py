"""Admin rules and the shared project memory (#984, slice 6 of #978).

The admin's rules are a field of up to 2,000 characters on the project record, loaded word
for word into a new home session. The project memory is a shared, capped (6 KB) text of
facts and dated lessons, written only by the project's active home coordinator in a home
turn (a ``PROJECT_MEMORY:`` block in its reply), read in full by home and by a new project
topic for its facts and the lessons naming its files or issue. The last five versions are
kept on the record for the admin to inspect or restore.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date as _date
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

#: Characters, not bytes: the field the admin types on the project record (#984).
RULES_MAX_CHARS = 2000
#: The shared project memory cap, in UTF-8 bytes (6 KB, about 1,500 tokens).
MEMORY_MAX_BYTES = 6 * 1024
#: How many recent saved memory snapshots stay on the project record.
MAX_VERSIONS = 5

PROJECT_MEMORY = "PROJECT_MEMORY:"
END_PROJECT_MEMORY = "END PROJECT_MEMORY"

_OPEN = re.compile(r"(?m)^[ \t]*" + re.escape(PROJECT_MEMORY) + r"[ \t]*$", re.I)
_CLOSE = re.compile(r"(?m)^[ \t]*" + re.escape(END_PROJECT_MEMORY) + r"[ \t]*$", re.I)
_META = re.compile(r"\s*\[(files|commit|recheck)(?::\s*([^\]]*))?\]\s*$", re.I)
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s*:\s*|\s+)(.+)$")
_OID = re.compile(r"^[0-9a-fA-F]{4,40}$")
_ISSUE_REF = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")
_PATH_TOKEN = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Fact:
    text: str
    files: Tuple[str, ...] = ()
    commit: str = ""


@dataclass(frozen=True)
class Lesson:
    date: str
    text: str
    files: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Memory:
    facts: Tuple[Fact, ...] = ()
    lessons: Tuple[Lesson, ...] = ()


def rules_of(record: Any) -> str:
    """The admin's rules from a project record/settings, word for word; "" when unset.

    A value over the 2,000-character cap is ignored on read as well as refused on write.
    """
    raw = record.get("rules") if isinstance(record, Mapping) else getattr(record, "rules", "")
    if not isinstance(raw, str) or len(raw) > RULES_MAX_CHARS:
        return ""
    return raw


def rules_problem(text: str) -> str:
    """Why *text* cannot be the admin's rules, or "" when it fits the 2,000-character cap."""
    if len(text) > RULES_MAX_CHARS:
        return (f"Rules unchanged: that is {len(text)} characters and the cap is "
                f"{RULES_MAX_CHARS}.")
    return ""


def _metadata(text: str) -> Tuple[str, Tuple[str, ...], str]:
    """Split trailing ``[files: …]`` / ``[commit: …]`` / ``[recheck]`` markers off *text*."""
    body = text.strip()
    files: Tuple[str, ...] = ()
    commit = ""
    while True:
        found = _META.search(body)
        if found is None:
            break
        kind = found.group(1).lower()
        value = (found.group(2) or "").strip()
        if kind == "files":
            files = tuple(part.strip() for part in value.split(",") if part.strip())
        elif kind == "commit":
            commit = value
        body = body[:found.start()].rstrip()
    return body, files, commit


def parse_memory(text: str) -> Tuple[Optional[Memory], str]:
    """Parse the canonical Facts/Lessons text; ``(Memory, "")`` or ``(None, reason)``."""
    text = str(text or "")
    if not text.strip():
        return Memory(), ""
    facts: List[Fact] = []
    lessons: List[Lesson] = []
    section = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        if lowered == "facts:":
            section = "facts"
            continue
        if lowered == "lessons:":
            section = "lessons"
            continue
        if not lowered.startswith("- "):
            return None, f"unrecognised memory line: {line[:80]}"
        if section not in ("facts", "lessons"):
            return None, "memory lines must sit under Facts: or Lessons:"
        body, files, commit = _metadata(line[2:].strip())
        if not body:
            return None, "an empty memory line is not allowed"
        if commit and not _OID.fullmatch(commit):
            return None, "a fact commit must be a hex object id"
        if section == "facts":
            facts.append(Fact(text=body, files=files, commit=commit))
            continue
        found = _DATE.match(body)
        if found is None:
            return None, "each lesson line must start with a YYYY-MM-DD date"
        try:
            _date.fromisoformat(found.group(1))
        except ValueError:
            return None, f"invalid lesson date {found.group(1)!r}"
        rest = (found.group(2) or "").strip()
        if not rest:
            return None, "each lesson line needs text after its date"
        lessons.append(Lesson(date=found.group(1), text=rest, files=files))
    return Memory(facts=tuple(facts), lessons=tuple(lessons)), ""


def _fact_line(fact: Fact, *, recheck: bool = False) -> str:
    line = "- " + fact.text
    if fact.files:
        line += " [files: " + ", ".join(fact.files) + "]"
    if fact.commit:
        line += " [commit: " + fact.commit + "]"
    if recheck:
        line += " [recheck]"
    return line


def _lesson_line(lesson: Lesson) -> str:
    line = f"- {lesson.date} {lesson.text}"
    if lesson.files:
        line += " [files: " + ", ".join(lesson.files) + "]"
    return line


def render_memory(memory: Memory, *, rechecked: Optional[Sequence[bool]] = None) -> str:
    """Canonical text for *memory*; recheck marks only on display, never stored."""
    parts: List[str] = []
    if memory.facts:
        marks = list(rechecked or [])
        lines = [_fact_line(fact, recheck=bool(marks[index]) if index < len(marks) else False)
                 for index, fact in enumerate(memory.facts)]
        parts.append("Facts:\n" + "\n".join(lines))
    if memory.lessons:
        parts.append("Lessons:\n" + "\n".join(_lesson_line(lesson)
                                              for lesson in memory.lessons))
    return "\n".join(parts)


def normalize_memory(raw: str) -> Tuple[Optional[str], str]:
    """Validate and canonicalize a project memory block; ``(text, "")`` or ``(None, why)``."""
    if len(str(raw or "").encode("utf-8")) > MEMORY_MAX_BYTES * 4:
        return None, "project memory is unchanged: the block is far over the 6 KB cap"
    memory, error = parse_memory(raw)
    if memory is None:
        return None, f"project memory is unchanged: {error}"
    canonical = render_memory(memory)
    if not canonical.strip():
        return None, "project memory is unchanged: the block was empty"
    size = len(canonical.encode("utf-8"))
    if size > MEMORY_MAX_BYTES:
        return None, (
            f"project memory is unchanged: that is {size} bytes and the cap is "
            f"{MEMORY_MAX_BYTES}. Merge or remove lines to fit it.")
    return canonical, ""


def memory_size(text: str) -> int:
    return len(str(text or "").encode("utf-8"))


def extract_memory_block(text: str) -> Tuple[str, Optional[str], Optional[str]]:
    """Pull ``PROJECT_MEMORY:`` blocks out of a reply: ``(body, block, reason)``."""
    text = str(text or "")
    if _OPEN.search(text) is None:
        return text, None, None
    kept: List[str] = []
    blocks: List[str] = []
    pos = 0
    while True:
        opened = _OPEN.search(text, pos)
        if opened is None:
            kept.append(text[pos:])
            break
        kept.append(text[pos:opened.start()])
        closing = _CLOSE.search(text, opened.end())
        if closing is None:
            blocks.append(text[opened.end():])
            break
        blocks.append(text[opened.end():closing.start()])
        pos = closing.end()
    body = "\n".join(part.strip("\n") for part in kept if part.strip()).strip()
    found = [block.strip("\n") for block in blocks if block.strip()]
    reason = ("more than one project memory block; the first was used"
              if len(blocks) > 1 else None)
    if not found:
        return body, None, "the project memory block was empty"
    return body, found[0], reason


# -- recheck and topic selection ---------------------------------------------------------

def _git_runner(channel: Any) -> Callable[..., Tuple[int, str]]:
    finder = getattr(channel, "_sandbox_git", None)
    git = finder() if callable(finder) else None
    if callable(git):
        return git

    def run(path: str, *args: str, timeout: float = 15) -> Tuple[int, str]:
        env = {key: value for key, value in os.environ.items()
               if key not in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")}
        try:
            done = subprocess.run(
                ["git", "-C", str(path), *args], capture_output=True, text=True,
                timeout=min(float(timeout), 5.0), env=env)
        except Exception as exc:                       # noqa: BLE001 - unknown means recheck
            return 1, str(exc)
        return done.returncode, (done.stdout or done.stderr or "")
    return run


def fact_recheck(channel: Any, project: Any, fact: Fact) -> bool:
    """Whether the files *fact* names changed after its commit (unknown counts as changed)."""
    if not fact.files or not fact.commit:
        return False
    if project is None:
        return False
    if not _OID.fullmatch(str(fact.commit or "")):
        return True
    cwd = str(getattr(project, "cwd", "") or "")
    if not cwd:
        return True
    try:
        code, out = _git_runner(channel)(
            cwd, "diff", "--name-only", "--no-ext-diff", "--no-textconv",
            str(fact.commit), "--", *fact.files, timeout=5)
    except Exception:                                  # noqa: BLE001 - fail safe to recheck
        return True
    if code != 0:
        return True
    return bool(str(out or "").strip())


def display_memory(channel: Any, project: Any, raw: str) -> str:
    """The memory as shown to home or the admin: *raw* with facts needing a recheck marked.

    An invalid or over-cap value is not shown (the caller uses :func:`memory_text_for_record`
    to fall back to the last valid version instead of trusting a forged/oversized field).
    """
    raw = str(raw or "").strip()
    if not raw:
        return ""
    memory, _error = parse_memory(raw)
    if memory is None:
        return ""
    canonical = render_memory(memory)
    if memory_size(canonical) > MEMORY_MAX_BYTES:
        return ""
    marks = [fact_recheck(channel, project, fact) for fact in memory.facts]
    return render_memory(memory, rechecked=marks)


def memory_text_for_record(record: Any) -> str:
    """The valid, within-cap memory text for *record*: current value, else last valid version.

    This keeps a forged/oversized ``memory`` write from being loaded or erasing the live
    memory on read: invalid/over-cap current values fall back to the newest valid snapshot.
    """
    if not isinstance(record, Mapping):
        return ""
    raw = record.get("memory")
    if isinstance(raw, str) and raw.strip():
        canonical, _error = normalize_memory(raw)
        if canonical is not None:
            return canonical
    for item in reversed(versions_of(record)):
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        canonical, _error = normalize_memory(text)
        if canonical is not None:
            return canonical
    return ""


def _lesson_matches(lesson: Lesson, text: str, issue_numbers: Sequence[str]) -> bool:
    refs = set(_ISSUE_REF.findall(lesson.text + " " + lesson.date))
    if refs & set(issue_numbers):
        return True
    for path in lesson.files:
        if path and path in text:
            return True
    for token in _PATH_TOKEN.findall(lesson.text):
        if token and token in text:
            return True
    return False


def topic_note(channel: Any, project: Any, *, title: str, brief: str) -> str:
    """Facts and matching lessons for a project's new topic, or "" when memory is empty."""
    if project is None:
        return ""
    store = getattr(getattr(channel, "state_link", None), "store", None)
    if store is None or not getattr(store, "ready", False):
        return ""
    try:
        from swarmly.state import keys as K
        record = store.read(K.project(str(getattr(project, "key", "") or ""))) or {}
    except Exception:                                  # noqa: BLE001 - no memory is fine
        return ""
    raw = memory_text_for_record(record)
    if not raw:
        return ""
    memory, _error = parse_memory(raw)
    if memory is None or not (memory.facts or memory.lessons):
        return ""
    text = f"{title}\n{brief}"
    issue_numbers = _ISSUE_REF.findall(text)
    facts_mem = Memory(facts=memory.facts, lessons=())
    facts_text = render_memory(
        facts_mem,
        rechecked=[fact_recheck(channel, project, fact) for fact in memory.facts])
    lessons = [lesson for lesson in memory.lessons
               if _lesson_matches(lesson, text, issue_numbers)]
    lessons_text = render_memory(Memory(lessons=tuple(lessons))) if lessons else ""
    if not facts_text and not lessons_text:
        return ""
    parts = ["Project memory (shared):"]
    if facts_text:
        parts.append(facts_text)
    if lessons_text:
        parts.append("Relevant lessons:\n" + lessons_text.split("\n", 1)[1]
                     if lessons_text.startswith("Lessons:\n") else lessons_text)
    return "\n".join(parts)


# -- versions on the project record ------------------------------------------------------

def versions_of(record: Any) -> List[Dict[str, Any]]:
    raw = record.get("memory_versions") if isinstance(record, Mapping) else None
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            out.append(dict(item))
    return out


def with_new_version(record: Mapping[str, Any], text: str, *, by: str,
                     at: str) -> Dict[str, Any]:
    """*record* with *text* as current memory and a new snapshot among the last five."""
    updated = dict(record)
    versions = versions_of(updated)
    highest = 0
    for item in versions:
        try:
            highest = max(highest, int(item.get("version") or 0))
        except (TypeError, ValueError):
            continue
    versions.append({"version": highest + 1, "at": at, "by": by, "text": text})
    updated["memory"] = text
    updated["memory_versions"] = versions[-MAX_VERSIONS:]
    updated["memory_updated_at"] = at
    updated["memory_updated_by"] = by
    return updated
