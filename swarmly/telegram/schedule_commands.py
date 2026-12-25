"""The admin's ``/schedule`` command and the shared schedule CONTROL actions (#991).

Both doors -- the Telegram command and the desk Schedules panel -- parse, validate and
encode a schedule into the same compact value, and both leave the same ``CONTROL
schedule.add`` / ``CONTROL schedule.cancel`` line.  The lease holder is the only bot that
runs the action: it re-validates the target against its own config, mints the admin-signed
authorization (``schedule_auth``) and writes the ``schedule/<id>`` record.

Pure parsing/formatting here; the two async apply helpers are the only store writes.
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote

from swarmly.state import schedules as S
from swarmly.state.records import (RecordError, ScheduleError, ScheduleSpec)
from swarmly.telegram import schedule_auth
from swarmly.telegram import schedule_runner

#: The two CONTROL actions the schedule command and desk panel share.
CONTROL_ACTIONS: Tuple[str, ...] = ("schedule.add", "schedule.cancel")

#: How an admin names an action in ``/schedule add`` (short or canonical).
ACTION_WORDS = {
    "pause": "bot.pause", "resume": "bot.resume", "offline": "bot.offline",
    "bot.pause": "bot.pause", "bot.resume": "bot.resume", "bot.offline": "bot.offline",
}

#: Actions that stop something and therefore ask for a second tap.
CONFIRM_ACTIONS = ("bot.pause", "bot.offline")

SCHEDULE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")

USAGE = ("/schedule add <pause|resume|offline> <target|*> "
         "<daily HH:MM | once YYYY-MM-DDTHH:MM:SSZ> "
         "[until <YYYY-MM-DD|UTC time>] [max_runs <N>]\n"
         "/schedule list\n"
         "/schedule cancel <id>\n"
         "/schedule confirm <code>")


class ScheduleCommandError(ValueError):
    """A schedule request that is refused: the message says why and nothing changed."""


@dataclass(frozen=True)
class ParsedSchedule:
    """The immutable fields of one schedule request, before an id is minted."""

    action: str
    target: str
    fire_at: Optional[str] = None
    at: Optional[str] = None
    until: Optional[str] = None
    max_runs: Optional[int] = None
    on_miss: str = "skip_notify"


def _validate_fields(parsed: ParsedSchedule, *, target: Optional[str] = None) -> None:
    try:
        ScheduleSpec(id="s-check", action=parsed.action,
                     target=parsed.target if target is None else target,
                     created_by="admin:0", fire_at=parsed.fire_at, at=parsed.at,
                     until=parsed.until, max_runs=parsed.max_runs, on_miss=parsed.on_miss)
    except (ScheduleError, RecordError) as exc:
        raise ScheduleCommandError(str(exc)) from None


def _parse_action(word: str) -> str:
    text = str(word or "").strip().lower()
    action = ACTION_WORDS.get(text)
    if action is None:
        raise ScheduleCommandError(
            f"unknown action '{word}'; allowed actions: pause, resume, offline")
    return action


def _parse_int(word: str, name: str) -> int:
    text = str(word or "").strip()
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise ScheduleCommandError(f"{name} must be a positive integer") from None
    if value < 1:
        raise ScheduleCommandError(f"{name} must be a positive integer")
    return value


def _parse_timing(rest: Sequence[str]) -> Tuple[Optional[str], Optional[str], int]:
    """Parse the timing expression; return ``(fire_at, at, consumed_words)``."""
    if not rest:
        raise ScheduleCommandError("a schedule needs a time: daily HH:MM or once UTC")
    word = str(rest[0]).strip()
    low = word.lower()
    if low == "daily":
        if len(rest) < 2:
            raise ScheduleCommandError("daily needs a UTC time HH:MM")
        return None, str(rest[1]).strip(), 2
    if low == "once":
        if len(rest) < 2:
            raise ScheduleCommandError("once needs a UTC time YYYY-MM-DDTHH:MM:SSZ")
        return str(rest[1]).strip(), None, 2
    if low in ("at", "fire_at"):
        if len(rest) < 2:
            raise ScheduleCommandError(f"{word} needs a UTC time")
        value = str(rest[1]).strip()
        if low == "fire_at" or "T" in value:
            return value, None, 2
        return None, value, 2
    if ":" in word and "T" not in word and "-" not in word:
        return None, word, 1
    if "T" in word:
        return word, None, 1
    raise ScheduleCommandError(
        f"cannot read time '{word}': use daily HH:MM or once YYYY-MM-DDTHH:MM:SSZ")


def _parse_options(words: Sequence[str]) -> Dict[str, str]:
    options: Dict[str, str] = {}
    index = 0
    while index < len(words):
        token = str(words[index]).strip()
        index += 1
        if "=" in token:
            key, _, value = token.partition("=")
            key = key.strip().lower()
            value = value.strip()
        else:
            key = token.lower()
            if key not in ("until", "max_runs", "on_miss"):
                raise ScheduleCommandError(
                    f"unknown option '{token}'; options are until, max_runs, on_miss")
            if index >= len(words):
                raise ScheduleCommandError(f"{key} needs a value")
            value = str(words[index]).strip()
            index += 1
        if key not in ("until", "max_runs", "on_miss"):
            raise ScheduleCommandError(
                f"unknown option '{key}'; options are until, max_runs, on_miss")
        if key in options:
            raise ScheduleCommandError(f"{key} was given twice")
        options[key] = value
    return options


def parse_add_argv(argv: Sequence[str]) -> ParsedSchedule:
    """Parse ``/schedule add ...`` words into a validated :class:`ParsedSchedule`."""
    words = [str(word).strip() for word in argv if str(word).strip()]
    if len(words) < 3:
        raise ScheduleCommandError("Usage: " + USAGE.splitlines()[0])
    action = _parse_action(words[0])
    target = words[1].strip()
    if target.lower() in ("all", "swarm"):
        target = "*"
    elif target.startswith("@"):
        target = target.lstrip("@")
    fire_at, at, used = _parse_timing(words[2:])
    rest = words[2 + used:]
    if rest and str(rest[0]).lower() == "utc":
        rest = rest[1:]
    options = _parse_options(rest)
    parsed = ParsedSchedule(action=action, target=target, fire_at=fire_at, at=at,
                            until=options.get("until"),
                            max_runs=(_parse_int(options["max_runs"], "max_runs")
                                      if "max_runs" in options else None),
                            on_miss=options.get("on_miss", "skip_notify"))
    _validate_fields(parsed)
    return parsed


def encode(parsed: ParsedSchedule) -> str:
    """The compact CONTROL-note value for one schedule request (no spaces)."""
    parts = [f"action={parsed.action}", f"target={parsed.target}"]
    if parsed.fire_at is not None:
        parts.append(f"fire_at={parsed.fire_at}")
    if parsed.at is not None:
        parts.append(f"at={parsed.at}")
    if parsed.until is not None:
        parts.append(f"until={parsed.until}")
    if parsed.max_runs is not None:
        parts.append(f"max_runs={parsed.max_runs}")
    if parsed.on_miss != "skip_notify":
        parts.append(f"on_miss={parsed.on_miss}")
    return ";".join(parts)


def parse_value(value: Any) -> ParsedSchedule:
    """Parse the compact CONTROL-note value back into a validated schedule request."""
    text = unquote(str(value or "")).strip()
    if not text:
        raise ScheduleCommandError("a schedule value is required")
    fields: Dict[str, str] = {}
    for part in text.split(";"):
        if not part:
            continue
        key, sep, item = part.partition("=")
        key = key.strip().lower()
        if not sep or key not in ("action", "target", "fire_at", "at", "until",
                                  "max_runs", "on_miss"):
            raise ScheduleCommandError(f"cannot read schedule field '{part}'")
        if key in fields:
            raise ScheduleCommandError(f"schedule field '{key}' was given twice")
        fields[key] = item.strip()
    if "action" not in fields or "target" not in fields:
        raise ScheduleCommandError("a schedule value needs action and target")
    fire_at = fields.get("fire_at")
    at = fields.get("at")
    parsed = ParsedSchedule(
        action=_parse_action(fields["action"]), target=fields["target"],
        fire_at=fire_at or None, at=at or None,
        until=fields.get("until") or None,
        max_runs=(_parse_int(fields["max_runs"], "max_runs")
                  if fields.get("max_runs") else None),
        on_miss=fields.get("on_miss", "skip_notify"))
    _validate_fields(parsed)
    return parsed


def _canonical_target(parsed: ParsedSchedule, *, config: Any = None,
                      known_targets: Optional[Iterable[str]] = None) -> ParsedSchedule:
    target = parsed.target
    if target == "*":
        return parsed
    resolved: Optional[str] = None
    if config is not None:
        resolved = schedule_runner.resolve_target(config, target)
        if resolved is None:
            raise ScheduleCommandError(
                f"unknown target '{target}': use * or a configured bot alias")
    elif known_targets is not None:
        names = [str(name).strip() for name in known_targets if str(name).strip()]
        for name in names:
            if name.lower() == target.lower():
                resolved = name
                break
        if resolved is None:
            raise ScheduleCommandError(
                f"unknown target '{target}': use * or a known bot alias")
    else:
        resolved = target
    if resolved == "*":
        return parsed
    if resolved is None or resolved == target:
        _validate_fields(parsed)
        return parsed
    canonical = replace(parsed, target=resolved)
    _validate_fields(canonical)
    return canonical


def validate_add_args(argv: Sequence[str], *, config: Any = None,
                      known_targets: Optional[Iterable[str]] = None) -> ParsedSchedule:
    """Parse and fully validate ``/schedule add ...`` for a surface."""
    parsed = parse_add_argv(argv)
    return _canonical_target(parsed, config=config, known_targets=known_targets)


def validate_add_value(value: Any, *, config: Any = None,
                       known_targets: Optional[Iterable[str]] = None) -> ParsedSchedule:
    """Parse and fully validate a CONTROL ``schedule.add`` value for a surface."""
    parsed = parse_value(value)
    return _canonical_target(parsed, config=config, known_targets=known_targets)


def needs_confirm(parsed_or_value: Any) -> bool:
    """Whether this schedule asks for a second tap (pause/offline or a daily job)."""
    parsed = (parsed_or_value if isinstance(parsed_or_value, ParsedSchedule)
              else parse_value(parsed_or_value))
    return parsed.at is not None or parsed.action in CONFIRM_ACTIONS


def describe(parsed_or_value: Any) -> str:
    """One readable line for a schedule request, for confirmations and replies."""
    parsed = (parsed_or_value if isinstance(parsed_or_value, ParsedSchedule)
              else parse_value(parsed_or_value))
    when = (f"once at {parsed.fire_at}" if parsed.fire_at is not None
            else f"daily at {parsed.at} UTC")
    extras: List[str] = []
    if parsed.until is not None:
        extras.append(f"until {parsed.until}")
    if parsed.max_runs is not None:
        extras.append(f"max_runs {parsed.max_runs}")
    tail = f" ({', '.join(extras)})" if extras else ""
    return f"{parsed.action} on {parsed.target} {when}{tail}"


def check_control_value(action: str, value: Any) -> Tuple[str, bool, str]:
    """Validate a CONTROL value *before* a confirm code is minted.

    Returns ``(error, needs_confirm, description)``; *error* is ``""`` when valid.
    """
    try:
        if action == "schedule.add":
            parsed = validate_add_value(value)
            return "", needs_confirm(parsed), describe(parsed)
        if action == "schedule.cancel":
            schedule_id = validate_cancel_value(value)
            return "", False, f"cancel schedule {schedule_id}"
        return f"unknown schedule action '{action}'", False, ""
    except ScheduleCommandError as exc:
        return str(exc), False, ""


def done_text(action: str, value: Any) -> str:
    """The short answer the press policy uses before the holder's own reply lands."""
    try:
        if action == "schedule.add":
            return f"Schedule {describe(value)}: added."
        if action == "schedule.cancel":
            return f"Schedule {validate_cancel_value(value)}: cancelled."
    except ScheduleCommandError:
        pass
    return "Schedule: done."


def validate_schedule_id(schedule_id: Any) -> str:
    text = str(schedule_id or "").strip()
    if not SCHEDULE_ID.match(text):
        raise ScheduleCommandError(
            "schedule id must be 1-64 chars of [A-Za-z0-9_.-]")
    return text


def parse_cancel_args(argv: Sequence[str]) -> str:
    words = [str(word).strip() for word in argv if str(word).strip()]
    if len(words) != 1:
        raise ScheduleCommandError("Usage: /schedule cancel <id>")
    return validate_schedule_id(words[0])


def encode_cancel(schedule_id: str) -> str:
    return f"id={validate_schedule_id(schedule_id)}"


def validate_cancel_value(value: Any, *,
                          existing_ids: Optional[Iterable[str]] = None) -> str:
    text = unquote(str(value or "")).strip()
    if text.lower().startswith("id="):
        text = text[3:].strip()
    if ";" in text or any(ch.isspace() for ch in text):
        raise ScheduleCommandError("a schedule id has no spaces")
    schedule_id = validate_schedule_id(text)
    if existing_ids is not None and schedule_id not in set(existing_ids):
        raise ScheduleCommandError(f"unknown schedule id '{schedule_id}'")
    return schedule_id


def signing_problem(config: Any) -> str:
    """Why this bot cannot mint a signed schedule right now, or ``""`` when it can."""
    if not schedule_auth.public_key_for(config):
        return "security.admin_public_key is not configured; nothing changed."
    if not schedule_auth.signing_key_for(config):
        return ("the admin signing key is not configured (security.admin_signing_key_env); "
                "nothing changed.")
    return ""


def new_schedule_id(existing: Iterable[str] = ()) -> str:
    known = set(existing)
    for _ in range(32):
        schedule_id = "s-" + secrets.token_hex(3)
        if schedule_id not in known:
            return schedule_id
    raise ScheduleCommandError("could not mint a unique schedule id; try again")


def prepare_signed_spec(config: Any, parsed: ParsedSchedule, *, admin_id: Any,
                        now: Optional[float] = None,
                        existing_ids: Iterable[str] = ()) -> ScheduleSpec:
    """Validate signing readiness, mint the id and sign the immutable schedule fields."""
    problem = signing_problem(config)
    if problem:
        raise ScheduleCommandError(problem)
    _validate_fields(parsed)
    try:
        admin = str(int(admin_id))
    except (TypeError, ValueError):
        raise ScheduleCommandError("the admin id is required to create a schedule") from None
    moment = time.time() if now is None else float(now)
    unsigned = ScheduleSpec(
        id=new_schedule_id(existing_ids), action=parsed.action, target=parsed.target,
        created_by=f"admin:{admin}", fire_at=parsed.fire_at, at=parsed.at,
        until=parsed.until, max_runs=parsed.max_runs, on_miss=parsed.on_miss)
    authorization = schedule_auth.sign_schedule(unsigned, schedule_auth.signing_key_for(config),
                                                valid_from=moment)
    if authorization is None:
        raise ScheduleCommandError("could not sign the schedule authorization; nothing changed.")
    signed = replace(unsigned, authorization=authorization)
    if not schedule_auth.verify_schedule(signed, schedule_auth.public_key_for(config)):
        raise ScheduleCommandError("the schedule signature did not verify; nothing changed.")
    return signed


def holder_problem(store: Any) -> str:
    if store is None or not getattr(store, "ready", False):
        return "the state store is not ready; nothing changed."
    try:
        holder = str(store.holder() or "").strip()
    except Exception:                              # noqa: BLE001 - unreadable is no authority
        holder = ""
    if not holder:
        return "no live lease holder holds the state store; nothing changed."
    if not store.holds_lease():
        return f"only the lease holder ({holder}) can change schedules; nothing changed."
    return ""


def prepare_add_write(store: Any, config: Any, value: Any, *, admin_id: Any,
                      now: Optional[float] = None) -> ScheduleSpec:
    """Validate and sign one schedule for insertion, without waiting for the store write."""
    problem = holder_problem(store)
    if problem:
        raise ScheduleCommandError(problem)
    parsed = validate_add_value(value, config=config)
    existing = [spec.id for spec in S.list_schedules(store)]
    return prepare_signed_spec(config, parsed, admin_id=admin_id, now=now,
                               existing_ids=existing)


def prepare_cancel_write(store: Any, value: Any) -> str:
    """Validate one cancellation for removal, without waiting for the store write."""
    problem = holder_problem(store)
    if problem:
        raise ScheduleCommandError(problem)
    existing = [spec.id for spec in S.list_schedules(store)]
    return validate_cancel_value(value, existing_ids=existing)


async def persist_add(store: Any, spec: ScheduleSpec) -> bool:
    return await S.add_schedule(store, spec)


async def persist_cancel(store: Any, schedule_id: str) -> bool:
    return await S.remove_schedule(store, schedule_id)


async def apply_add(store: Any, config: Any, value: Any, *, admin_id: Any,
                    now: Optional[float] = None) -> ScheduleSpec:
    """Validate, sign and insert one schedule as the lease holder; raises on refusal."""
    spec = prepare_add_write(store, config, value, admin_id=admin_id, now=now)
    if not await persist_add(store, spec):
        raise ScheduleCommandError(
            "the state store refused the schedule write (lost lease or conflict); nothing changed.")
    return spec


async def apply_cancel(store: Any, value: Any, *,
                       now: Optional[float] = None) -> str:
    """Validate and remove one schedule as the lease holder; raises on refusal."""
    schedule_id = prepare_cancel_write(store, value)
    if not await persist_cancel(store, schedule_id):
        raise ScheduleCommandError(
            f"the state store refused to cancel {schedule_id} (lost lease or conflict); "
            "nothing changed.")
    return schedule_id


def added_text(spec: ScheduleSpec) -> str:
    parsed = ParsedSchedule(action=spec.action, target=spec.target, fire_at=spec.fire_at,
                            at=spec.at, until=spec.until, max_runs=spec.max_runs,
                            on_miss=spec.on_miss)
    return f"Schedule {spec.id} added: {describe(parsed)}."


def list_text(specs: Sequence[ScheduleSpec]) -> str:
    """The admin's read-only list of schedules (ids, when, counters, last run)."""
    if not specs:
        return "No schedules."
    lines = ["Schedules:"]
    for spec in specs:
        when = (f"once at {spec.fire_at}" if spec.fire_at is not None
                else f"daily at {spec.at} UTC")
        extras: List[str] = []
        if spec.until is not None:
            extras.append(f"until {spec.until}")
        if spec.max_runs is not None:
            extras.append(f"runs {spec.runs}/{spec.max_runs}")
        elif spec.fire_at is None:
            extras.append(f"runs {spec.runs}")
        if spec.last_run:
            extras.append(f"last {spec.last_status or '?'} {spec.last_run}")
        tail = f" ({', '.join(extras)})" if extras else ""
        lines.append(f"{spec.id}: {spec.action} on {spec.target} {when}{tail}")
    lines.append("Cancel with /schedule cancel <id>.")
    return "\n".join(lines)
