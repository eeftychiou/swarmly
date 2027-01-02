"""Admin rules and the shared project memory (#984, slice 6 of #978).

The admin's rules are a field of up to 2,000 characters on the project record, loaded word
for word into a new home session. The project memory is a shared, capped (6 KB) text of
facts and dated lessons, written only by the project's active home coordinator in a home
turn (a ``PROJECT_MEMORY:`` block, or small ``PROJECT_MEMORY_EDIT:`` lines applied
all-or-nothing), read in full by home and by a new project topic for its facts and the
lessons naming its files or issue. Near the cap the next home turn is prompted once per
crossing to consolidate. The last five versions are kept on the record for the admin to
inspect or restore.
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
#: Distinct line family for small entry-by-entry edits (#1116 S3).
PROJECT_MEMORY_EDIT = "PROJECT_MEMORY_EDIT:"
#: Consolidation prompt threshold: 80% of the 6 KB cap (4,915 bytes).
CONSOLIDATE_BYTES = 4915
#: Project-record field remembering one consolidation prompt per crossing.
CONSOLIDATION_FIELD = "memory_consolidation_bytes"

_OPEN = re.compile(r"(?m)^[ \t]*" + re.escape(PROJECT_MEMORY) + r"[ \t]*$", re.I)
_CLOSE = re.compile(r"(?m)^[ \t]*" + re.escape(END_PROJECT_MEMORY) + r"[ \t]*$", re.I)
_META = re.compile(r"\s*\[(files|commit|recheck)(?::\s*([^\]]*))?\]\s*$", re.I)
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s*:\s*|\s+)(.+)$")
_OID = re.compile(r"^[0-9a-fA-F]{4,40}$")
_ISSUE_REF = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")
_PATH_TOKEN = re.compile(r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+")
_EDIT_LINE = re.compile(r"^[ \t]*PROJECT_MEMORY_EDIT:[ \t]*(.*?)[ \t]*$", re.I)
_KIND_WORD = re.compile(r"^(fact|facts|lesson|lessons)(?:\s*:\s*|\s+)")
_KIND_COLON = re.compile(r"^(fact|facts|lesson|lessons)\s*:\s*", re.I)
_DATE_AT_START = re.compile(r"^\d{4}-\d{2}-\d{2}(?:\s|:|$)")
_REPLACE_SPLIT = re.compile(r"\s*(?:=>|->|::|\|)\s*")
_REPLACE_WORD = re.compile(r"\s+(?:with|to)\s+", re.I)
_FILES_MARK = re.compile(r"\[files\b", re.I)
_COMMIT_MARK = re.compile(r"\[commit\b", re.I)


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


@dataclass(frozen=True)
class MemoryEdit:
    """One parsed ``PROJECT_MEMORY_EDIT: add|replace|remove`` line (#1116 S3)."""

    action: str
    kind: str = ""                  # explicit new-entry kind or target filter
    old: str = ""                   # target substring for replace/remove
    text: str = ""
    date: str = ""
    files: Tuple[str, ...] = ()
    commit: str = ""
    new_raw: str = ""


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


# -- small edits: PROJECT_MEMORY_EDIT (#1116 S3) ----------------------------------------

def strip_memory_edit_lines(text: str) -> str:
    """*text* without its ``PROJECT_MEMORY_EDIT:`` lines (outside code fences)."""
    out: List[str] = []
    fenced = False
    for raw in str(text or "").splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        if body.strip().startswith("```"):
            fenced = not fenced
            out.append(raw)
            continue
        if not fenced and _EDIT_LINE.match(body):
            continue
        out.append(raw)
    return "".join(out).strip()


def _kind_name(word: str) -> str:
    return "lesson" if str(word or "").lower().startswith("lesson") else "fact"


def _strip_kind(raw: str) -> Tuple[str, str]:
    """Split an optional leading ``fact:`` / ``lesson:`` (or lowercase keyword)."""
    text = str(raw or "").strip()
    match = _KIND_COLON.match(text)
    if match is None:
        match = _KIND_WORD.match(text)
    if match is None:
        return "", text
    return _kind_name(match.group(1)), text[match.end():].strip()


def _strip_kind_colon(raw: str) -> Tuple[str, str]:
    match = _KIND_COLON.match(str(raw or "").strip())
    if match is None:
        return "", str(raw or "").strip()
    return _kind_name(match.group(1)), str(raw or "").strip()[match.end():].strip()


def _metadata_flags(text: str) -> Tuple[str, Tuple[str, ...], str, bool, bool]:
    body, files, commit = _metadata(text)
    return (body, files, commit, bool(_FILES_MARK.search(text)),
            bool(_COMMIT_MARK.search(text)))


def _build_entry(raw: str, kind: str, *, default_date: str = "",
                 default_files: Sequence[str] = (), default_commit: str = ""
                 ) -> Tuple[Optional[Tuple[str, str, str, Tuple[str, ...], str]], str]:
    """Validate one edited entry: ``((kind, text, date, files, commit), "")`` or error."""
    body, files, commit, has_files, has_commit = _metadata_flags(raw)
    chosen_files = tuple(files) if has_files else tuple(default_files)
    if kind == "lesson":
        date = default_date
        text = body
        found = _DATE.match(body)
        if found is not None:
            date = found.group(1)
            try:
                _date.fromisoformat(date)
            except ValueError:
                return None, f"invalid lesson date {date!r}"
            text = (found.group(2) or "").strip()
        if not date:
            return None, "a lesson needs a YYYY-MM-DD date before its text"
        if not text:
            return None, "a lesson needs text"
        return ("lesson", text, date, chosen_files, ""), ""
    if not body:
        return None, "a memory entry needs text"
    chosen_commit = commit if has_commit else str(default_commit or "")
    if chosen_commit and not _OID.fullmatch(chosen_commit):
        return None, "a fact commit must be a hex object id"
    return ("fact", body, "", chosen_files, chosen_commit), ""


def _split_replace(rest: str) -> Tuple[str, str, str]:
    """Split ``replace <old> => <new>`` (also accepts ``->``, ``::``, ``|``, with, to)."""
    found = _REPLACE_SPLIT.search(rest)
    if found is not None:
        return rest[:found.start()], found.group(0), rest[found.end():]
    found = _REPLACE_WORD.search(rest)
    if found is not None:
        return rest[:found.start()], found.group(0), rest[found.end():]
    return rest, "", ""


def _parse_edit_line(rest: str) -> Tuple[Optional[MemoryEdit], str]:
    parts = str(rest or "").strip().split(None, 1)
    if not parts:
        return None, "PROJECT_MEMORY_EDIT needs add, replace or remove"
    action = parts[0].lower()
    body = parts[1].strip() if len(parts) > 1 else ""
    if action not in ("add", "replace", "remove"):
        return None, f"unknown PROJECT_MEMORY_EDIT action '{parts[0]}'"
    if action == "add":
        kind, remaining = _strip_kind(body)
        if not kind:
            kind = "lesson" if _DATE_AT_START.match(remaining) else "fact"
        entry, why = _build_entry(remaining, kind)
        if entry is None:
            return None, why
        kind2, text, date, files, commit = entry
        return MemoryEdit(action="add", kind=kind2, text=text, date=date,
                          files=files, commit=commit), ""
    if action == "remove":
        kind, old = _strip_kind_colon(body)
        if not old:
            return None, "PROJECT_MEMORY_EDIT remove needs a substring to match"
        return MemoryEdit(action="remove", kind=kind, old=old), ""
    old_part, _sep, new_part = _split_replace(body)
    if not _sep:
        return None, "PROJECT_MEMORY_EDIT replace needs '<old substring> => <new entry>'"
    kind, old = _strip_kind_colon(old_part.strip())
    if not old:
        return None, "PROJECT_MEMORY_EDIT replace needs a substring to match"
    if not new_part.strip():
        return None, "PROJECT_MEMORY_EDIT replace needs replacement text"
    return MemoryEdit(action="replace", kind=kind, old=old,
                      new_raw=new_part.strip()), ""


def parse_memory_edit_lines(text: str
                            ) -> Tuple[List[MemoryEdit], List[Tuple[str, str]]]:
    """``(edits, refusals)`` for every ``PROJECT_MEMORY_EDIT:`` line outside fences."""
    edits: List[MemoryEdit] = []
    refusals: List[Tuple[str, str]] = []
    fenced = False
    for raw in str(text or "").splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        match = _EDIT_LINE.match(raw)
        if match is None:
            continue
        edit, why = _parse_edit_line(match.group(1))
        if edit is None:
            refusals.append((stripped, why or "invalid PROJECT_MEMORY_EDIT"))
        else:
            edits.append(edit)
    return edits, refusals


def apply_memory_edits(current_text: str,
                       edits: Sequence[MemoryEdit]) -> Tuple[Optional[str], str]:
    """Apply *edits* in order all-or-nothing; ``(canonical, "")`` or ``(None, reason)``."""
    memory, error = parse_memory(str(current_text or ""))
    if memory is None:
        return None, f"project memory is unchanged: {error}"
    facts = list(memory.facts)
    lessons = list(memory.lessons)

    def normal(text: str) -> str:
        return " ".join(str(text or "").split()).casefold()

    def duplicate(text: str, ignore: Optional[Tuple[str, int]] = None) -> bool:
        key = normal(text)
        for index, fact in enumerate(facts):
            if ignore == ("fact", index):
                continue
            if normal(fact.text) == key:
                return True
        for index, lesson in enumerate(lessons):
            if ignore == ("lesson", index):
                continue
            if normal(lesson.text) == key:
                return True
        return False

    def find(old: str, kind_filter: str) -> List[Tuple[str, int]]:
        needle = normal(old)
        found: List[Tuple[str, int]] = []
        if kind_filter in ("", "fact"):
            for index, fact in enumerate(facts):
                if needle in normal(fact.text):
                    found.append(("fact", index))
        if kind_filter in ("", "lesson"):
            for index, lesson in enumerate(lessons):
                if needle in normal(f"{lesson.date} {lesson.text}"):
                    found.append(("lesson", index))
        return found

    for edit in edits:
        if edit.action == "add":
            if duplicate(edit.text):
                return None, f"duplicate memory entry: '{edit.text}'"
            if edit.kind == "lesson":
                lessons.append(Lesson(date=edit.date, text=edit.text,
                                      files=tuple(edit.files)))
            else:
                facts.append(Fact(text=edit.text, files=tuple(edit.files),
                                  commit=edit.commit))
            continue
        matches = find(edit.old, edit.kind)
        if not matches:
            return None, f"no memory entry matches '{edit.old}'"
        if len(matches) > 1:
            return None, (f"'{edit.old}' matches {len(matches)} memory entries; "
                          "give a unique substring")
        section, index = matches[0]
        if edit.action == "remove":
            (facts if section == "fact" else lessons).pop(index)
            continue
        old_entry = facts[index] if section == "fact" else lessons[index]
        kind_word, raw_new = _strip_kind(edit.new_raw)
        new_kind = kind_word or section
        default_date = old_entry.date if section == "lesson" else ""
        default_commit = old_entry.commit if section == "fact" else ""
        entry, why = _build_entry(raw_new, new_kind, default_date=default_date,
                                  default_files=old_entry.files,
                                  default_commit=default_commit)
        if entry is None:
            return None, why
        kind2, text2, date2, files2, commit2 = entry
        if duplicate(text2, ignore=(section, index)):
            return None, f"duplicate memory entry: '{text2}'"
        if section == "fact":
            facts.pop(index)
        else:
            lessons.pop(index)
        if kind2 == "lesson":
            target = index if section == "lesson" and index <= len(lessons) else len(lessons)
            lessons.insert(target, Lesson(date=date2, text=text2, files=tuple(files2)))
        else:
            target = index if section == "fact" and index <= len(facts) else len(facts)
            facts.insert(target, Fact(text=text2, files=tuple(files2), commit=commit2))

    canonical = render_memory(Memory(facts=tuple(facts), lessons=tuple(lessons)))
    canonical, error = normalize_memory(canonical)
    if canonical is None:
        return None, error
    return canonical, ""


# -- consolidation threshold and crossing state (#1116 S3) ------------------------------

def consolidate_threshold(limits: Any = None) -> int:
    """The configured consolidation threshold, defaulting to :data:`CONSOLIDATE_BYTES`."""
    if limits is None:
        return CONSOLIDATE_BYTES
    raw = getattr(limits, "project_memory_consolidate_bytes", CONSOLIDATE_BYTES)
    if isinstance(raw, bool):
        return CONSOLIDATE_BYTES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return CONSOLIDATE_BYTES
    return value if value > 0 else CONSOLIDATE_BYTES


def clear_consolidation_state(record: Mapping[str, Any], canonical: str,
                              threshold: int) -> Dict[str, Any]:
    """*record* with the crossing state removed once memory is below *threshold*."""
    updated = dict(record)
    if memory_size(canonical) < threshold:
        updated.pop(CONSOLIDATION_FIELD, None)
    return updated
