"""The desk's turn ledger: every worker's spooled rows, deduped by turn id (#701).

Workers carry up to :data:`~swarmly.telegram.usage.SPOOL_BATCH` compact rows in their
pulse after the desk's last acknowledged cursor; the desk acks a per-alias cursor map in
its own pulse. This module stores the rows once (``<state_dir>/desk-ledger.jsonl``) and
derives the ack map from its own first-acceptance order, so a replay of an older batch
never moves an ack backward and a restart rebuilds the same set and cursors.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from swarmly.telegram import usage as usage_mod

logger = logging.getLogger("swarmly.telegram.desk.ledger")


class DeskLedger:
    """Rows received from workers, deduped by :func:`usage.entry_spool_id`."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = Path(path) if path is not None else None
        self.entries: List[usage_mod.Entry] = []
        self._ids: set[str] = set()
        self._load()

    # -- storage -------------------------------------------------------------------------
    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError:                                    # pragma: no cover - unreadable file
            logger.warning("desk ledger: could not read %s", self.path, exc_info=True)
            return
        for line in raw.splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                entry = usage_mod.Entry.from_dict(json.loads(text))
            except (ValueError, TypeError, KeyError):
                logger.warning("desk ledger: skipping an unreadable stored row")
                continue
            spool_id = str(entry.turn_id or "").strip()
            if not spool_id:
                spool_id = usage_mod.entry_spool_id(entry)
                entry = dataclasses.replace(entry, turn_id=spool_id)
            if spool_id in self._ids:
                continue
            self.entries.append(entry)
            self._ids.add(spool_id)

    def _append(self, entry: usage_mod.Entry) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry.to_dict(), sort_keys=True) + "\n")
        except OSError:                                    # pragma: no cover - full disk
            logger.warning("desk ledger: could not persist %s", entry.turn_id, exc_info=True)

    # -- ingest --------------------------------------------------------------------------
    def ingest(self, alias: str, spool: Any) -> int:
        """Take one pulse's spool block for verified sender *alias*; return new row count.

        Unknown aliases, malformed blocks and rows are dropped (never partially trusted):
        * more than :data:`SPOOL_BATCH` rows rejects the whole block;
        * each row is decoded by :func:`usage.from_spool_row`, which validates keys, caps
          and non-negative finite numbers and rejects an embedded alias conflict;
        * dedup is first-wins by spool id (turn_id or its deterministic legacy id);
        * only accepted rows can advance an ack, so a duplicate replay never moves one back.
        """
        sender = str(alias or "").strip()
        if not sender:
            return 0
        if not isinstance(spool, dict):
            return 0
        rows = spool.get("rows")
        if rows is None:
            return 0
        if not isinstance(rows, list):
            logger.warning("desk ledger: spool rows from %s are not a list", sender)
            return 0
        if len(rows) > usage_mod.SPOOL_BATCH:
            logger.warning("desk ledger: spool from %s carries %d rows (max %d); dropped",
                           sender, len(rows), usage_mod.SPOOL_BATCH)
            return 0
        accepted = 0
        for raw in rows:
            try:
                entry = usage_mod.from_spool_row(raw, alias=sender)
            except (ValueError, TypeError) as exc:
                logger.warning("desk ledger: dropped a row from %s: %s", sender, exc)
                continue
            spool_id = usage_mod.entry_spool_id(entry)
            if spool_id in self._ids:
                continue
            self._ids.add(spool_id)
            self.entries.append(entry)
            self._append(entry)
            accepted += 1
        return accepted

    # -- reading -------------------------------------------------------------------------
    def rows(self) -> List[usage_mod.Entry]:
        return list(self.entries)

    def acks(self) -> Dict[str, str]:
        """Latest accepted spool id per alias, in the desk's own acceptance order."""
        ack: Dict[str, str] = {}
        seen: Dict[str, str] = {}
        for entry in self.entries:
            key = str(entry.alias or "").strip()
            if not key:
                continue
            lower = key.lower()
            previous = seen.get(lower)
            if previous is not None and previous != key:
                ack.pop(previous, None)
            seen[lower] = key
            ack[key] = usage_mod.entry_spool_id(entry)
        return ack

    def cursor(self, alias: str) -> Optional[str]:
        wanted = str(alias or "").strip().lower()
        for entry in reversed(self.entries):
            if str(entry.alias or "").strip().lower() == wanted:
                return usage_mod.entry_spool_id(entry)
        return None

    def __len__(self) -> int:
        return len(self.entries)
