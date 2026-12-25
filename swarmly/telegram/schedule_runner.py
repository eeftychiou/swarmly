"""The lease holder fires admin schedules when due (#687 slice 2, #990).

One beat of the ``StoreLease`` holder scans the ``schedule/<id>`` records (#989) and, for
each due slot:

* requires an admin-signed authorization over the immutable fields (``schedule_auth``),
  the creator still matching this bot's admin, the target alias still resolving, and this
  bot still holding the lease (unsigned/forged records are refused);
* claims it in the store before acting (``last_run`` = the slot, ``last_status`` =
  ``claimed``); the key is lease-holder-owned and term-fenced, so a handover or restart
  cannot fire the same slot twice;
* records the run as one ``CONTROL`` note (``control_press.PressPolicy.log_line`` with
  ``via=schedule``) and applies it locally for ``*`` or itself; peer bots apply the note
  only after re-checking the lease holder, the signed schedule record, the admin creator
  and that the run slot is current (no stale replay);
* missed slots (more than :data:`GRACE_SECONDS` late) are skipped and the admin is told in
  the control topic; a daily schedule then moves to its next day.

``WAKE`` stays retired: this module only fires admin-created schedule records.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, List, Optional

from swarmly.state import keys as K
from swarmly.state import schedules as S
from swarmly.state.records import SCHEDULE_ACTIONS, ScheduleSpec
from swarmly.telegram import schedule_auth

logger = logging.getLogger("swarmly.telegram.schedule_runner")

#: How late a due slot may still run before it is skipped and the admin told (#990).
GRACE_SECONDS = 300.0
#: How far a peer's clock may differ from the run slot before refusing the note.
CLOCK_SKEW_SECONDS = 60.0
#: The ``via=`` marker of a CONTROL note the lease holder fired for a schedule.
VIA = "schedule"
_DAY = 86400.0


@dataclass(frozen=True)
class Plan:
    """What one schedule wants at *now*: nothing, run *slot*, skip *slot*, or finish."""

    outcome: str                    # "idle" | "run" | "missed" | "finished"
    slot: float = 0.0
    slot_iso: str = ""


def _parse_utc(text: Any, *, date_end: bool = False) -> Optional[float]:
    """A UTC timestamp (``...Z``) or, when *date_end*, a date as the end of that UTC day."""
    if not isinstance(text, str):
        return None
    value = text.strip()
    try:
        if len(value) == 10 and value[4] == "-" and value[7] == "-":
            day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if date_end:
                day = day.replace(hour=23, minute=59, second=59)
            return day.timestamp()
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def format_utc(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(moment)))


def _midnight(moment: float) -> float:
    day = datetime.fromtimestamp(float(moment), tz=timezone.utc)
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()


def _at_on_day(at: str, day_ts: float, *, plus_days: int = 0) -> float:
    hour, minute = (int(part) for part in str(at).split(":", 1))
    return _midnight(day_ts) + plus_days * _DAY + hour * 3600 + minute * 60


def _first_at_or_after(at: str, moment: float) -> float:
    slot = _at_on_day(at, moment)
    return slot if slot >= moment else slot + _DAY


def _next_at_after(at: str, moment: float) -> float:
    slot = _at_on_day(at, moment)
    return slot if slot > moment else slot + _DAY


def _latest_at_or_before(at: str, moment: float) -> float:
    slot = _at_on_day(at, moment)
    return slot if slot <= moment else slot - _DAY


def plan_for(spec: ScheduleSpec, *, created_at: Optional[float] = None,
             now: float) -> Plan:
    """What *spec* wants at *now*: idle, run, missed or finished."""
    if spec.fire_at is not None:
        slot = _parse_utc(spec.fire_at)
        if slot is None or spec.last_run is not None:
            return Plan("finished")
        if now < slot:
            return Plan("idle")
        iso = format_utc(slot)
        if now - slot <= GRACE_SECONDS:
            return Plan("run", slot, iso)
        return Plan("missed", slot, iso)

    if spec.max_runs is not None and spec.runs >= spec.max_runs:
        return Plan("finished")
    until = _parse_utc(spec.until, date_end=True) if spec.until is not None else None
    last = _parse_utc(spec.last_run) if spec.last_run is not None else None
    if spec.last_run is not None and last is None:
        return Plan("finished")                    # unreadable marker: never fire blind
    if last is not None:
        candidate = _next_at_after(spec.at, last)
    elif created_at is not None and float(created_at) <= now:
        candidate = _first_at_or_after(spec.at, float(created_at))
    else:
        # No usable creation time: the most recent slot if it is still inside the grace
        # window (a schedule created just before its slot), else the next one.
        recent = _latest_at_or_before(spec.at, now)
        candidate = (recent if now - recent <= GRACE_SECONDS
                     else _next_at_after(spec.at, now))
    # The signed max_runs window starts at the admin-signed valid_from: a lease holder that
    # resets the unsigned runs/last_run fields gains no slot beyond max_runs (#994 note).
    valid_from = schedule_auth.valid_from_for(spec)
    if valid_from is not None:
        first = _first_at_or_after(spec.at, float(valid_from))
        if candidate < first:
            candidate = first
        if spec.max_runs is not None:
            index = int(round((candidate - first) / _DAY))
            if index >= spec.max_runs:
                return Plan("finished")
    if until is not None and candidate > until:
        return Plan("finished")
    if candidate > now:
        return Plan("idle")
    if now - candidate <= GRACE_SECONDS:
        return Plan("run", candidate, format_utc(candidate))
    latest = _latest_at_or_before(spec.at, now)
    if until is not None and latest > until:
        latest = _latest_at_or_before(spec.at, until)
        if latest < candidate:
            return Plan("finished")
    return Plan("missed", latest, format_utc(latest))


def slot_matches(spec: ScheduleSpec, slot: float) -> bool:
    """Whether *slot* is an occurrence the signed schedule actually authorizes."""
    if spec.fire_at is not None:
        fire = _parse_utc(spec.fire_at)
        return fire is not None and format_utc(slot) == format_utc(fire)
    if spec.at is None:
        return False
    try:
        hour, minute = (int(part) for part in str(spec.at).split(":", 1))
        when = datetime.fromtimestamp(float(slot), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return False
    if (when.hour, when.minute, when.second, when.microsecond) != (hour, minute, 0, 0):
        return False
    until = _parse_utc(spec.until, date_end=True) if spec.until is not None else None
    if until is not None and float(slot) > until:
        return False
    valid_from = schedule_auth.valid_from_for(spec)
    if valid_from is not None:
        first = _first_at_or_after(spec.at, float(valid_from))
        if float(slot) < first:
            return False
        if spec.max_runs is not None:
            index = int(round((float(slot) - first) / _DAY))
            if index >= spec.max_runs:
                return False
    return True


def admin_creator_ok(created_by: Any, admin_id: Any) -> bool:
    """Whether *created_by* names *admin_id* (the numeric id or ``admin:<id>``)."""
    if admin_id is None:
        return False
    try:
        admin = str(int(admin_id))
    except (TypeError, ValueError):
        admin = str(admin_id).strip()
    if not admin:
        return False
    text = str(created_by or "").strip().lower()
    return text in (admin, f"admin:{admin}")


def resolve_target(config: Any, target: Any) -> Optional[str]:
    """Resolve a stored target to its configured alias, ``*``, or None if no longer known."""
    text = str(target or "").strip()
    if text == "*":
        return "*"
    if not text:
        return None
    resolver = getattr(config, "bot_alias_for", None)
    if callable(resolver):
        try:
            found = resolver(text)
        except Exception:                          # noqa: BLE001 - an unknown name is no target
            found = None
        if found:
            return str(found).strip()
    ident = getattr(config, "identity", None)
    bare = text.lstrip("@").lower()
    for name in (getattr(ident, "alias", None), getattr(ident, "name", None),
                 getattr(ident, "username", None)):
        if name and bare == str(name).strip().lstrip("@").lower():
            return str(getattr(ident, "alias", "") or "").strip()
    for alias, handle in dict(getattr(config, "peers", None) or {}).items():
        if bare in (str(alias).strip().lower(), str(handle).strip().lstrip("@").lower()):
            return str(alias).strip()
    return None


def schedule_target_matches(config: Any, stored_target: Any, note_target: Any) -> bool:
    """Whether a CONTROL note's target is the schedule record's target."""
    stored = str(stored_target or "").strip()
    noted = str(note_target or "").strip()
    if stored == "*" or noted == "*":
        return stored == "*" and noted == "*"
    left = resolve_target(config, stored)
    right = resolve_target(config, noted)
    return bool(left and right and left.lower() == right.lower())


def control_line(spec: ScheduleSpec, *, target: str, admin_id: Any, moment: float,
                 slot_iso: str) -> str:
    """The CONTROL line for one scheduled run, carrying its schedule/run proof fields."""
    from swarmly.telegram import control_press as press_mod
    line = press_mod.PressPolicy.log_line(spec.action, target, str(admin_id), moment,
                                          done=True)
    return f"{line} via={VIA} schedule={spec.id} run={slot_iso}"


def _holds_lease(store: Any) -> bool:
    try:
        return bool(store is not None and getattr(store, "ready", False)
                    and store.holds_lease())
    except Exception:                              # noqa: BLE001 - unreadable is no authority
        return False


async def notify_admin(channel: Any, text: str) -> None:
    """Tell the admin in the control topic (machine notice; works while frozen)."""
    try:
        chat_id, thread_id = channel._control_chat()
    except Exception:                              # noqa: BLE001 - fall back to the home chat
        chat_id = getattr(getattr(getattr(channel, "config", None), "identity", None),
                          "home_channel_id", None)
        thread_id = None
    if not chat_id:
        return
    try:
        await channel.send(text, chat_id=int(chat_id), thread_id=thread_id, notice=True,
                           allow_when_frozen=True, address_peers=False)
    except Exception:                              # noqa: BLE001 - a failed notice is logged
        logger.warning("schedules: could not tell the admin %r", text, exc_info=True)


def scheduled_note_allowed(config: Any, store: Any, note: Any, *, sender: str) -> bool:
    """Whether a peer may apply a CONTROL note as the lease holder's scheduled run.

    The sender must be the live lease holder in the shared store; the note must carry
    ``via=schedule``, ``schedule=<id>`` and ``run=<slot>``; and the stored schedule must
    match the action and target, its creator must still be this bot's admin, and its record
    must show that slot claimed or done. A forged note, a stale one from a former holder,
    or one with no matching schedule record is refused.
    """
    if str(getattr(note, "via", "") or "") != VIA:
        return False
    schedule_id = str(getattr(note, "schedule", "") or "").strip()
    run = str(getattr(note, "run", "") or "").strip()
    action = str(getattr(note, "action", "") or "")
    if not schedule_id or not run or action not in SCHEDULE_ACTIONS:
        return False
    if store is None or not getattr(store, "ready", False):
        return False
    try:
        holder = store.lease().held_by(store.server_now())
    except Exception:                              # noqa: BLE001 - unreadable is no authority
        return False
    if not holder or str(holder).strip().lower() != str(sender or "").strip().lower():
        return False
    spec = S.get_schedule(store, schedule_id)
    if spec is None or spec.action != action:
        return False
    if not schedule_target_matches(config, spec.target, getattr(note, "target", "")):
        return False
    if spec.last_run != run or spec.last_status not in ("claimed", "ok"):
        return False
    slot = _parse_utc(run)
    if slot is None or not slot_matches(spec, slot):
        return False
    try:
        now = float(store.server_now())
    except Exception:                              # noqa: BLE001 - no clock, no proof
        return False
    if now < slot - CLOCK_SKEW_SECONDS or now - slot > GRACE_SECONDS + CLOCK_SKEW_SECONDS:
        return False
    if not schedule_auth.verify_schedule(spec, schedule_auth.public_key_for(config)):
        return False
    admin_id = getattr(getattr(config, "identity", None), "admin_user_id", None)
    return admin_creator_ok(spec.created_by, admin_id)


def status_text(schedules: Optional[List[ScheduleSpec]]) -> str:
    """One compact read-only line of the schedules for ``/status``."""
    if schedules is None:
        return "unknown"
    if not schedules:
        return "none"
    rows: List[str] = []
    for spec in schedules:
        when = (f"fire_at={spec.fire_at}" if spec.fire_at is not None
                else f"at={spec.at}")
        extra = []
        if spec.until is not None:
            extra.append(f"until={spec.until}")
        if spec.max_runs is not None:
            extra.append(f"max_runs={spec.max_runs}")
        extra.append(f"runs={spec.runs}")
        if spec.last_run:
            extra.append(f"last_run={spec.last_run}")
        if spec.last_status:
            extra.append(f"last_status={spec.last_status}")
        rows.append(f"{spec.id}:{spec.action}->{spec.target}@{when}({','.join(extra)})")
    return " ; ".join(rows)


async def _run_one(channel: Any, store: Any, spec: ScheduleSpec, *, now: float) -> str:
    key = K.schedule(spec.id)
    created_at: Optional[float] = None
    try:
        entry = getattr(getattr(store, "log", None), "entries", {}).get(key)
        if entry is not None:
            created_at = float(entry.at)
    except Exception:                              # noqa: BLE001 - no creation time
        created_at = None
    config = getattr(channel, "config", None)
    admin_id = getattr(getattr(config, "identity", None), "admin_user_id", None)
    public_key = schedule_auth.public_key_for(config)
    authorized = schedule_auth.verify_schedule(spec, public_key)
    creator_ok = admin_creator_ok(spec.created_by, admin_id)
    if not authorized or not creator_ok:
        if not _holds_lease(store):
            return ""
        removed = await S.remove_schedule(store, spec.id)
        if not removed:
            return ""
        why = ("it has no valid admin authorization" if not authorized
               else f"its creator ({spec.created_by}) is no longer the admin")
        await notify_admin(channel, f"⚠️ Schedule {spec.id} ({spec.action} "
                                    f"target={spec.target}) was refused and removed: {why}.")
        return f"{spec.id}: refused"

    plan = plan_for(spec, created_at=created_at, now=now)
    if plan.outcome == "idle":
        return ""
    if plan.outcome == "finished":
        return f"{spec.id}: finished" if await S.finish_schedule(store, spec.id) else ""

    if plan.outcome == "missed":
        if not _holds_lease(store):
            return ""
        claimed = replace(spec, last_run=plan.slot_iso, last_status="missed")
        if not await S.save_schedule(store, claimed):
            return ""
        if not _holds_lease(store):
            logger.warning("schedules: lease lost after missed claim for %s", spec.id)
            return ""
        text = (f"⚠️ Schedule {spec.id} ({spec.action} target={spec.target}) was missed at "
                f"{plan.slot_iso} by more than {int(GRACE_SECONDS // 60)} minutes; "
                "skipped.")
        if spec.at is not None:
            text += " It moves to the next day."
        await notify_admin(channel, text)
        if spec.fire_at is not None:
            await S.finish_schedule(store, spec.id)
        return f"{spec.id}: missed"

    # A due run. Re-check the creator, the target alias and the lease before claiming.
    if not _holds_lease(store):
        return ""
    target = resolve_target(config, spec.target)
    problem = f"its target ({spec.target}) is no longer a known bot" if not target else ""
    if problem:
        refused = replace(spec, last_run=plan.slot_iso, last_status="refused")
        if not await S.save_schedule(store, refused):
            return ""
        if not _holds_lease(store):
            logger.warning("schedules: lease lost after refusal claim for %s", spec.id)
            return ""
        await notify_admin(channel, f"⚠️ Schedule {spec.id} ({spec.action} "
                                    f"target={spec.target}) was skipped: {problem}.")
        if spec.fire_at is not None:
            await S.finish_schedule(store, spec.id)
        return f"{spec.id}: refused"

    claim = replace(spec, last_run=plan.slot_iso, last_status="claimed")
    if not await S.save_schedule(store, claim):
        return ""
    # The claim is written; make sure it is still ours right before acting.
    if not _holds_lease(store):
        logger.warning("schedules: lease lost after claim for %s; not acting", spec.id)
        return ""
    target = resolve_target(config, spec.target)
    if not target or not admin_creator_ok(spec.created_by, admin_id) \
            or not schedule_auth.verify_schedule(spec, public_key):
        final = replace(claim, last_status="refused")
        if await S.save_schedule(store, final):
            await notify_admin(channel, f"⚠️ Schedule {spec.id} ({spec.action} "
                                        f"target={spec.target}) was skipped: authority "
                                        "changed at fire time.")
        return f"{spec.id}: refused"

    line = control_line(spec, target=target, admin_id=admin_id, moment=now,
                        slot_iso=plan.slot_iso)
    posted = True
    post_error = ""
    try:
        await channel._post_control_note(line)
    except Exception as exc:                       # noqa: BLE001 - local run may still apply
        posted = False
        post_error = str(exc)
        logger.warning("schedules: could not post CONTROL for %s", spec.id, exc_info=True)

    local_ok = True
    local_error = ""
    own_alias = str(getattr(getattr(config, "identity", None), "alias", "") or "").strip()
    if target == "*" or target.lower() == own_alias.lower():
        try:
            applied = channel._run_control_now(spec.action)
            if applied is False:
                local_ok = False
                local_error = f"{spec.action} is not carried out here"
        except Exception as exc:                   # noqa: BLE001 - refused by this bot
            local_ok = False
            local_error = str(exc)

    if not local_ok:
        status = "refused"
    elif not posted:
        status = "failed"
    else:
        status = "ok"
    runs = spec.runs + 1 if status == "ok" else spec.runs
    final = replace(claim, last_status=status, runs=runs)
    if not await S.save_schedule(store, final):
        logger.warning("schedules: could not record the run of %s", spec.id)
    if status != "ok":
        why = local_error or post_error or "the CONTROL note could not be posted"
        await notify_admin(channel, f"⚠️ Schedule {spec.id} ({spec.action} "
                                    f"target={spec.target}) did not run: {why}.")
    return f"{spec.id}: {status}"


async def run_due(channel: Any, store: Any, *, now: Optional[float] = None) -> List[str]:
    """Fire every schedule due at *now*; only the store's lease holder acts."""
    if store is None or not getattr(store, "ready", False):
        return []
    moment = time.time() if now is None else float(now)
    try:
        if not store.holds_lease():
            return []
        await store.refresh()
    except Exception:                              # noqa: BLE001 - unreadable store: no act
        logger.warning("schedules: could not read the store", exc_info=True)
        return []
    if not store.holds_lease():
        return []
    done: List[str] = []
    for spec in S.list_schedules(store):
        try:
            outcome = await _run_one(channel, store, spec, now=moment)
        except Exception:                          # noqa: BLE001 - one schedule, not the beat
            logger.warning("schedules: %s failed", spec.id, exc_info=True)
            outcome = ""
        if outcome:
            done.append(outcome)
    return done
