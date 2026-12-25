"""Admin schedules in the shared state store (#687 slice 1, #989).

One schedule is one record at ``schedule/<id>`` (:mod:`swarmly.state.keys`); only the lease
holder writes it, so creation, updates, claims and removal are fenced by the fold's term and
every bot and the desk read the same records. This slice holds the record and its
persistence; the lease holder's firing tick is #990 and the admin commands / desk panel are
#991.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Union

from swarmly.state import keys as K
from swarmly.state.records import (SCHEDULE_ACTIONS, SCHEDULE_ON_MISS, SCHEDULE_STATUS,
                                   RecordError, ScheduleError, ScheduleSpec)

logger = logging.getLogger("swarmly.state.schedules")

ScheduleLike = Union[ScheduleSpec, Dict[str, Any]]

__all__ = ["SCHEDULE_ACTIONS", "SCHEDULE_ON_MISS", "SCHEDULE_STATUS", "ScheduleError",
           "ScheduleLike", "ScheduleSpec", "add_schedule", "cancel_schedule",
           "finish_schedule", "get_schedule", "list_schedules", "remove_schedule",
           "save_schedule"]


def _ready(store: Any) -> bool:
    return store is not None and bool(getattr(store, "ready", False))


def _spec(value: Any) -> ScheduleSpec:
    if isinstance(value, ScheduleSpec):
        value.validate()
        return value
    if isinstance(value, dict):
        return ScheduleSpec.from_dict(value)
    raise ScheduleError("a schedule record is required")


def _key_of(schedule_id: Any) -> Optional[str]:
    """``schedule/<id>`` when *schedule_id* round-trips through the key pattern, else None."""
    if not isinstance(schedule_id, str):
        return None
    key = K.schedule(schedule_id)
    return key if K.valid(key) and K.schedule_of(key) == schedule_id else None


def get_schedule(store: Any, schedule_id: str) -> Optional[ScheduleSpec]:
    """The schedule at ``schedule/<schedule_id>``, or None when absent or unreadable."""
    key = _key_of(schedule_id)
    if store is None or key is None:
        return None
    try:
        data = store.read(key)
    except Exception:                                  # noqa: BLE001 - a bad read is absent
        logger.warning("schedules: could not read %s", schedule_id, exc_info=True)
        return None
    if data is None:
        return None
    try:
        spec = ScheduleSpec.from_dict(data)
    except RecordError as exc:
        logger.warning("schedules: ignoring unreadable %s: %s", schedule_id, exc)
        return None
    if spec.id != schedule_id:
        logger.warning("schedules: ignoring %s whose record id is %r", schedule_id, spec.id)
        return None
    return spec


def list_schedules(store: Any) -> List[ScheduleSpec]:
    """Every valid schedule record, in schedule-id order."""
    if store is None:
        return []
    try:
        keys = store.keys(K.SCHEDULE_PREFIX)
    except Exception:                                  # noqa: BLE001 - unreadable is empty
        logger.warning("schedules: could not list schedules", exc_info=True)
        return []
    out: List[ScheduleSpec] = []
    for key in keys:
        schedule_id = K.schedule_of(key)
        spec = get_schedule(store, schedule_id) if schedule_id else None
        if spec is not None:
            out.append(spec)
    return out


async def add_schedule(store: Any, spec: ScheduleLike) -> bool:
    """Create a new schedule (insert only). True when the store applied the write."""
    record = _spec(spec)
    if not _ready(store):
        return False
    key = K.schedule(record.id)
    try:
        await store.refresh()
        if store.read(key) is not None:
            return False                                # insert only: never overwrite
        result = await store.write(key, record.to_dict(), base=store.version(key))
    except Exception:                                  # noqa: BLE001 - refused, not fatal
        logger.warning("schedules: could not add %s", record.id, exc_info=True)
        return False
    return bool(getattr(result, "applied", False))


async def save_schedule(store: Any, spec: ScheduleLike) -> bool:
    """Write a schedule over its key (create or update), CAS against the fresh version."""
    record = _spec(spec)
    if not _ready(store):
        return False
    key = K.schedule(record.id)
    try:
        await store.refresh()
        current = store.read(key)
        if isinstance(current, dict):
            old_runs = current.get("runs")
            if (isinstance(old_runs, int) and not isinstance(old_runs, bool)
                    and record.runs < old_runs):
                logger.warning("schedules: refusing to lower runs of %s from %s to %s",
                               record.id, old_runs, record.runs)
                return False
        result = await store.write(key, record.to_dict(), base=store.version(key))
    except Exception:                                  # noqa: BLE001 - refused, not fatal
        logger.warning("schedules: could not save %s", record.id, exc_info=True)
        return False
    return bool(getattr(result, "applied", False))


async def remove_schedule(store: Any, schedule_id: str) -> bool:
    """Remove a schedule record (cancelled or finished). False when absent or unapplied."""
    key = _key_of(schedule_id)
    if not _ready(store) or key is None:
        return False
    try:
        await store.refresh()
        if store.read(key) is None:
            return False
        result = await store.write(key, None, base=store.version(key))
    except Exception:                                  # noqa: BLE001 - refused, not fatal
        logger.warning("schedules: could not remove %s", schedule_id, exc_info=True)
        return False
    return bool(getattr(result, "applied", False))


async def cancel_schedule(store: Any, schedule_id: str) -> bool:
    """The admin cancelled the schedule: its record is removed."""
    return await remove_schedule(store, schedule_id)


async def finish_schedule(store: Any, schedule_id: str) -> bool:
    """The schedule finished (ran, or hit until/max_runs): its record is removed."""
    return await remove_schedule(store, schedule_id)
