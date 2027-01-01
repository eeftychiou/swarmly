"""The records of the topic registry (``docs/design/topic-registry.md`` §1a), as plain data.

Every record round-trips through JSON: ``to_dict`` drops empty optional fields and
``from_dict`` ignores fields it does not know, so a newer bot's record still loads on an older
one (forward compatible) and an older bot's record loads on a newer one (missing fields take
their defaults). Enumerated fields are checked on load; a bad value raises ``RecordError`` so a
malformed write is refused rather than folded into the state.

Times are ISO-8601 UTC strings, as in the design; ``now_iso`` makes one.
"""

from __future__ import annotations

import re
import time
from dataclasses import MISSING, asdict, dataclass, field, fields
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional, Type, TypeVar

T = TypeVar("T", bound="Record")

TOPIC_STATUS = ("open", "closed")
PROVIDERS = ("github", "gitlab", "gdrive", "cloud", "local", "topic")
LINK_KINDS = ("issue", "pr", "doc", "folder", "file", "task")
LINK_ROLES = ("tracking", "work", "reference")
LINK_STATUS = ("open", "closed", "abandoned")
#: How a work item got placed in its topic (#1069): home ROUTE, accepted plan, #1071
#: tracking step, an admin request, or an existing builder topic.
LINK_PLACEMENTS = ("", "route", "plan", "tracking", "admin", "builder")
#: Why an issue was routed to its work topic (#1020), one line of at most this many chars.
REASON_CAP = 240
PHASES = ("research", "design", "development", "review", "qa", "done", "blocked")
EFFORTS = ("low", "medium", "high", "xhigh", "max", "default")
MODEL_SOURCES = ("profile", "topic")
CHANGE_FIELDS = ("role", "model", "effort", "status", "phase", "assignees",
                 "subject", "archived")
ROTATION_REASONS = ("drift", "turns", "age", "admin")
SCHEDULE_ACTIONS = ("bot.pause", "bot.resume", "bot.offline")
SCHEDULE_ON_MISS = ("skip_notify",)
SCHEDULE_STATUS = ("claimed", "ok", "missed", "skipped", "refused", "failed")


class RecordError(ValueError):
    """A record that does not match the data dictionary."""


class ScheduleError(RecordError):
    """A schedule record outside the closed set, time shape or bounds (#989)."""


def now_iso(clock: Any = time.time) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(clock())))


def clean_reason(value: object) -> str:
    """One line, collapsed whitespace, capped at :data:`REASON_CAP`."""
    text = " ".join(str(value or "").split())
    if len(text) > REASON_CAP:
        text = text[:max(0, REASON_CAP - 1)].rstrip() + "…"
    return text


def _check(name: str, value: Any, allowed: tuple, *, optional: bool = True) -> None:
    if value is None and optional:
        return
    if value not in allowed:
        raise RecordError(f"{name}={value!r}; allowed: {', '.join(allowed)}")


@dataclass
class Record:
    """Shared JSON behaviour. Subclasses list their nested record fields in ``NESTED``."""

    #: field name -> (record class, "one" | "list" | "map")
    NESTED: ClassVar[Dict[str, Any]] = {}

    def validate(self) -> None:
        """Raise RecordError when a field breaks the data dictionary."""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, Record):
                value = value.to_dict()
            elif isinstance(value, list):
                value = [v.to_dict() if isinstance(v, Record) else v for v in value]
            elif isinstance(value, dict):
                value = {k: v.to_dict() if isinstance(v, Record) else v
                         for k, v in value.items()}
            if value is None or value == [] or value == {}:
                if f.default is not MISSING or f.default_factory is not MISSING:  # type: ignore
                    continue                          # an empty optional field is left out
            out[f.name] = value
        return out

    @classmethod
    def from_dict(cls: Type[T], data: Any) -> T:
        if not isinstance(data, dict):
            raise RecordError(f"{cls.__name__}: expected an object, got {type(data).__name__}")
        nested = cls.NESTED or {}
        kwargs: Dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in data:
                continue
            value = data[f.name]
            if f.name in nested and value is not None:
                kind, shape = nested[f.name]
                if shape == "one":
                    value = kind.from_dict(value)
                elif shape == "list":
                    value = [kind.from_dict(v) for v in value or []]
                elif shape == "map":
                    value = {str(k): kind.from_dict(v) for k, v in (value or {}).items()}
            kwargs[f.name] = value
        missing = [f.name for f in fields(cls) if f.default is MISSING and f.default_factory is MISSING  # type: ignore
                   and f.name not in kwargs]
        if missing:
            raise RecordError(f"{cls.__name__}: missing {', '.join(missing)}")
        record = cls(**kwargs)
        record.validate()
        return record


def same_modulo_new_defaults(cls: Type[Record], stored: Any, fresh: Any) -> bool:
    """Whether *stored* loads and serialises to *fresh*, i.e. it differs only by new defaults.

    A record written before a release added a field has no entry for it; loading it fills the
    defaults and serialising emits them, so the normalised form equals the newer build's
    record when nothing really changed (#1038). Nested records take their defaults the same
    way. A malformed stored record is never equal, so the next sync rewrites it.
    """
    try:
        return cls.from_dict(stored).to_dict() == fresh
    except RecordError:
        return False


@dataclass
class Assignment(Record):
    agent: str
    role: str                                   # the design's ``as`` (a Python keyword)
    assigned_by: str
    assigned_at: str
    #: #1070: the effective reasoning effort for this bot on this item; empty = no override.
    effort: str = ""
    #: #1070: one-line note when the requested effort was lowered or ignored.
    effort_note: str = ""

    def validate(self) -> None:
        _check("effort", self.effort, ("",) + tuple(level for level in EFFORTS
                                                     if level != "default"))
        if self.effort_note and (len(self.effort_note) > REASON_CAP
                                 or "\n" in self.effort_note
                                 or "\r" in self.effort_note):
            raise RecordError("assignment effort_note must be one line of at most "
                              f"{REASON_CAP} characters")

    def to_dict(self) -> Dict[str, Any]:
        out = super().to_dict()
        out["as"] = out.pop("role")
        if not self.effort:
            out.pop("effort", None)
        if not self.effort_note:
            out.pop("effort_note", None)
        return out

    @classmethod
    def from_dict(cls, data: Any) -> "Assignment":
        if isinstance(data, dict) and "as" in data and "role" not in data:
            data = {**data, "role": data["as"]}
        return super().from_dict(data)


@dataclass
class Link(Record):
    id: str
    provider: str
    kind: str
    ref: str
    role: str
    added_by: str
    added_at: str
    updated_by: str = ""
    updated_at: str = ""
    title: str = ""
    #: The GitHub issue a PR link belongs to (full issue URL); empty for legacy links.
    issue: str = ""
    #: Why the issue was routed to this topic (#1020); empty when not recorded.
    reason: str = ""
    #: Paths a merged PR changed, from the provider (#1019); empty when not recorded.
    changed_files: List[str] = field(default_factory=list)
    status: Optional[str] = None
    phase: Optional[str] = None
    phase_at: Optional[str] = None
    blocked_on: Optional[str] = None
    #: #1083: the bot that designed the item, recorded explicitly by the coordinator
    #: (``PHASE: #N design — designer @<alias>``), never inferred from the issue author.
    designer: str = ""
    assignees: List[Assignment] = field(default_factory=list)
    #: #1120: reviewers on a tracking or reference link. Work links keep role assignments
    #: in ``assignees``; this extra field is ignored by older bots on load (safe rollback).
    reviewers: List[Assignment] = field(default_factory=list)
    #: #1071: open dependencies holding this work item back, as ``owner/repo#N``.
    depends_on: List[str] = field(default_factory=list)
    #: #1071: why ``Depends on:`` could not be read (reported, never silently ignored).
    deps_error: str = ""
    #: #1069: how home/admin placed this work item in its topic (empty = legacy/unknown).
    placement: str = ""

    NESTED: ClassVar[Dict[str, Any]] = {"assignees": (Assignment, "list"),
                                        "reviewers": (Assignment, "list")}

    def validate(self) -> None:
        _check("provider", self.provider, PROVIDERS, optional=False)
        _check("kind", self.kind, LINK_KINDS, optional=False)
        _check("role", self.role, LINK_ROLES, optional=False)
        _check("status", self.status, LINK_STATUS)
        _check("phase", self.phase, PHASES)
        if self.role != "work" and (self.status or self.phase or self.assignees):
            raise RecordError(f"link {self.id}: only a work item has status, phase or "
                              "assignees")
        if self.role == "work" and self.reviewers:
            raise RecordError(f"link {self.id}: only a tracking or reference link has "
                              "reviewers")
        if any(a.role != "reviewer" for a in self.reviewers):
            raise RecordError(f"link {self.id}: only a reviewer can be in reviewers")
        if self.role == "work" and (self.status is None or self.phase is None):
            raise RecordError(f"link {self.id}: a work item needs a status and a phase (§1a)")
        if self.reason and (len(self.reason) > REASON_CAP or "\n" in self.reason
                            or "\r" in self.reason):
            raise RecordError(f"link {self.id}: reason must be one line of at most "
                              f"{REASON_CAP} characters")
        if self.depends_on and self.role != "work":
            raise RecordError(f"link {self.id}: only a work item waits on dependencies")
        if self.deps_error and (len(self.deps_error) > REASON_CAP
                                or "\n" in self.deps_error or "\r" in self.deps_error):
            raise RecordError(f"link {self.id}: deps_error must be one line of at most "
                              f"{REASON_CAP} characters")
        _check("placement", self.placement, LINK_PLACEMENTS)
        if self.placement and self.role != "work":
            raise RecordError(f"link {self.id}: only a work item has a placement")


@dataclass
class Change(Record):
    at: str
    field: str
    to: Any
    by: str
    # ``from`` is a keyword: kept as ``old`` in Python, ``from`` in JSON.
    old: Any = None
    agent: str = ""
    link: str = ""

    def validate(self) -> None:
        _check("field", self.field, CHANGE_FIELDS, optional=False)

    def to_dict(self) -> Dict[str, Any]:
        out = super().to_dict()
        if "old" in out:
            out["from"] = out.pop("old")
        return out

    @classmethod
    def from_dict(cls, data: Any) -> "Change":
        if isinstance(data, dict) and "from" in data:
            data = {k: v for k, v in data.items() if k != "from"} | {"old": data["from"]}
        return super().from_dict(data)


@dataclass
class Binding(Record):
    """An agent in a topic: configuration and identity, never live availability."""

    role: str
    runtime: str
    model: str
    effort: str
    linked_by: str
    linked_at: str
    model_source: str = "profile"

    def validate(self) -> None:
        _check("effort", self.effort, EFFORTS, optional=False)
        _check("model_source", self.model_source, MODEL_SOURCES, optional=False)


@dataclass
class Topic(Record):
    """``topic/<id>``: written only by the lease holder."""

    topic_id: int
    chat_id: int
    title: str
    status: str
    opened_by: str
    opened_at: str
    #: One short sentence about the topic's main subject (#1019); untrusted when from GitHub.
    subject: str = ""
    #: Where the subject came from: ``github``, ``coordinator`` or ``admin`` (#1019).
    subject_source: str = ""
    last_activity: str = ""
    closed_at: Optional[str] = None
    links: List[Link] = field(default_factory=list)
    agents: Dict[str, Binding] = field(default_factory=dict)
    history: List[Change] = field(default_factory=list)
    #: ``/cleanup keep`` in the topic: /cleanup never deletes it (admin, 26 Oct: kept topics
    #: are decided in the group, not as ids in config.yaml).
    keep: bool = False
    #: Archived topic record: excluded from default and ``state=closed`` views until ``all`` (#597).
    archived: bool = False
    #: When/why/by the topic was archived, and whether Telegram still has to agree (#1021).
    archived_at: Optional[str] = None
    archived_by: str = ""
    archive_reason: str = ""
    archive_pending: bool = False
    #: Admin-approved root item(s) of the topic as ``owner/repo#N`` (#1132). Any swarm
    #: item inside this topic, or referencing an item already in it, is in scope.
    approved_roots: List[str] = field(default_factory=list)

    NESTED: ClassVar[Dict[str, Any]] = {"links": (Link, "list"), "agents": (Binding, "map"),
              "history": (Change, "list")}

    def validate(self) -> None:
        _check("status", self.status, TOPIC_STATUS, optional=False)
        _check("subject_source", self.subject_source,
               ("", "github", "coordinator", "admin"))
        if self.subject and (len(self.subject) > 240 or "\n" in self.subject
                             or "\r" in self.subject):
            raise RecordError(f"topic {self.topic_id}: subject must be one line of at most "
                              "240 characters")
        if self.archive_reason and (len(self.archive_reason) > REASON_CAP
                                    or "\n" in self.archive_reason
                                    or "\r" in self.archive_reason):
            raise RecordError(f"topic {self.topic_id}: archive reason must be one line "
                              f"of at most {REASON_CAP} characters")
        seen = set()
        for link in self.links:
            if link.id in seen:
                raise RecordError(f"topic {self.topic_id}: link id {link.id} twice")
            seen.add(link.id)
        for root in self.approved_roots:
            if not isinstance(root, str) or not re.fullmatch(
                    r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+", root):
                raise RecordError(
                    f"topic {self.topic_id}: approved root {root!r} must be owner/repo#N")

    def link(self, link_id: str) -> Optional[Link]:
        return next((link for link in self.links if link.id == link_id), None)

    def next_link_id(self) -> str:
        used = {int(link.id[1:]) for link in self.links
                if link.id.startswith("L") and link.id[1:].isdigit()}
        return f"L{max(used, default=0) + 1}"


@dataclass
class Rotation(Record):
    at: str
    reason: str

    def validate(self) -> None:
        _check("reason", self.reason, ROTATION_REASONS, optional=False)


@dataclass
class AgentInTopic(Record):
    """``topic/<id>/agent/<alias>``: that binding's session, written only by that agent."""

    session_id: Optional[str] = None
    started_at: Optional[str] = None
    turns: int = 0
    rotations: int = 0
    handover: Optional[str] = None
    last_rotation: Optional[Rotation] = None
    #: link id -> the agent's last turn on that work item
    last_activity: Dict[str, str] = field(default_factory=dict)
    #: input tokens of this agent's last turn in this topic's session (#983); None unknown.
    input_tokens: Optional[int] = None

    NESTED: ClassVar[Dict[str, Any]] = {"last_rotation": (Rotation, "one")}


@dataclass
class Profile(Record):
    """``agent/<alias>/profile``: published by the agent from its config.yaml."""

    alias: str
    handle: str
    runtime: str
    default_model: str
    default_effort: str = "default"
    #: #1070: levels the adapter accepts; [] = no effort setting, None = older profile.
    efforts: Optional[List[str]] = None
    capabilities: List[str] = field(default_factory=list)
    role_preference: Optional[str] = None
    max_turns: Optional[int] = None
    max_age_hours: Optional[float] = None

    def validate(self) -> None:
        _check("default_effort", self.default_effort, EFFORTS, optional=False)
        if self.efforts is not None:
            allowed = tuple(level for level in EFFORTS if level != "default")
            for level in self.efforts:
                _check("efforts", level, allowed, optional=False)



_SCHEDULE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
_SCHEDULE_TARGET = re.compile(r"^(?:\*|[A-Za-z0-9_.-]{1,64})\Z")
_SCHEDULE_AT = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d\Z")
_SCHEDULE_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_SCHEDULE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")


def _schedule_enum(name: str, value: Any, allowed: tuple, *, optional: bool = False) -> None:
    if value is None and optional:
        return
    if value not in allowed:
        raise ScheduleError(f"{name}={value!r}; allowed: {', '.join(allowed)}")


def _schedule_text(name: str, value: Any, *, limit: int = 128) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit \
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ScheduleError(
            f"{name} must be a printable non-empty string of at most {limit} chars")


def _schedule_time(name: str, value: Any, *, allow_date: bool = False) -> None:
    if not isinstance(value, str):
        raise ScheduleError(f"{name} must be an ISO-8601 UTC timestamp")
    if _SCHEDULE_UTC.match(value):
        try:
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise ScheduleError(f"{name}={value!r} is not a valid UTC timestamp") from exc
        return
    if allow_date and _SCHEDULE_DATE.match(value):
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            raise ScheduleError(f"{name}={value!r} is not a valid UTC date") from exc
        return
    allowed = "YYYY-MM-DDTHH:MM:SSZ" + (" or YYYY-MM-DD" if allow_date else "")
    raise ScheduleError(f"{name}={value!r} must be {allowed}")


@dataclass
class ScheduleSpec(Record):
    """One admin schedule (#687 slice 1, #989), at ``schedule/<id>`` (lease holder only).

    A one-off has ``fire_at``; a daily has ``at`` (UTC HH:MM) and at least one of ``until``
    or ``max_runs``. ``on_miss`` is closed to ``skip_notify``: a missed schedule is skipped
    and the admin is told, never fired late. Actions are a closed list (no free text/shell).
    """

    id: str
    action: str
    target: str
    created_by: str
    fire_at: Optional[str] = None
    at: Optional[str] = None
    until: Optional[str] = None
    max_runs: Optional[int] = None
    on_miss: str = "skip_notify"
    last_run: Optional[str] = None
    last_status: Optional[str] = None
    runs: int = 0
    #: The admin's Ed25519 authorization over the immutable fields (#990); required to fire.
    authorization: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.id, str) or not _SCHEDULE_ID.match(self.id):
            raise ScheduleError("id must be 1-64 chars of [A-Za-z0-9_.-]")
        _schedule_enum("action", self.action, SCHEDULE_ACTIONS)
        if not isinstance(self.target, str) or not _SCHEDULE_TARGET.match(self.target):
            raise ScheduleError("target must be '*' or a bot alias ([A-Za-z0-9_.-])")
        _schedule_text("created_by", self.created_by)
        if (self.fire_at is None) == (self.at is None):
            raise ScheduleError("a schedule needs exactly one of fire_at or at")
        if self.fire_at is not None:
            _schedule_time("fire_at", self.fire_at)
        if self.at is not None:
            if not isinstance(self.at, str) or not _SCHEDULE_AT.match(self.at):
                raise ScheduleError("at must be a UTC time HH:MM")
            if self.until is None and self.max_runs is None:
                raise ScheduleError("a daily schedule needs until or max_runs")
        if self.until is not None:
            _schedule_time("until", self.until, allow_date=True)
        if self.max_runs is not None:
            if isinstance(self.max_runs, bool) or not isinstance(self.max_runs, int) \
                    or self.max_runs < 1:
                raise ScheduleError("max_runs must be a positive integer")
        _schedule_enum("on_miss", self.on_miss, SCHEDULE_ON_MISS)
        if self.last_run is not None:
            _schedule_time("last_run", self.last_run)
        _schedule_enum("last_status", self.last_status, SCHEDULE_STATUS, optional=True)
        if isinstance(self.runs, bool) or not isinstance(self.runs, int) or self.runs < 0:
            raise ScheduleError("runs must be a non-negative integer")
        if self.authorization is not None and not isinstance(self.authorization, dict):
            raise ScheduleError("authorization must be a signed object")

    @classmethod
    def from_dict(cls, data: Any) -> "ScheduleSpec":
        try:
            return super().from_dict(data)
        except ScheduleError:
            raise
        except RecordError as exc:
            raise ScheduleError(str(exc)) from exc


def as_dict(record: Any) -> Dict[str, Any]:
    """A record or a plain dict, as a plain dict."""
    if isinstance(record, Record):
        return record.to_dict()
    if isinstance(record, dict):
        return dict(record)
    return asdict(record)
