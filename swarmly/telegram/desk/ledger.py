"""The desk's turn ledger: every worker's spooled rows, deduped by sender and turn id (#701).

Workers carry up to :data:`~swarmly.telegram.usage.SPOOL_BATCH` compact rows in their
pulse after the desk's last acknowledged cursor; the desk acks a per-alias cursor map in
its own pulse. This module stores the rows once (``<state_dir>/desk-ledger.jsonl``), keys
dedup on ``(verified alias, spool id)`` so one peer can never shadow another's rail, and
keeps per-alias desk acceptance order in ``<state_dir>/desk-ledger-acks.json`` so an
acknowledged id moves only forward — even past a rejected-but-identified row — and
survives a restart.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from swarmly.telegram import usage as usage_mod

logger = logging.getLogger("swarmly.telegram.desk.ledger")


def _identified_id(raw: Any) -> Optional[str]:
    """The spool id carried by a raw wire row (validated string only), even if the row is bad."""
    if not isinstance(raw, dict):
        return None
    found = False
    value: Any = None
    for key in ("id", "turn_id"):
        if key in raw:
            if found and raw[key] != value:
                return None
            value, found = raw[key], True
    if not found or not isinstance(value, str):
        return None
    spool_id = value.strip()
    if not spool_id or len(spool_id) > usage_mod.SPOOL_ID_CHARS:
        return None
    return spool_id


class DeskLedger:
    """Rows received from workers, deduped per ``(verified sender, spool id)``."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = Path(path) if path is not None else None
        self.ack_path = (self.path.with_name(f"{self.path.stem}-acks.json")
                         if self.path is not None else None)
        self.entries: List[usage_mod.Entry] = []
        #: normalized alias -> spool ids in the desk's own first-seen order
        self._order: Dict[str, List[str]] = {}
        self._seen: Dict[str, set[str]] = {}
        #: stored row keys: (normalized alias, spool id)
        self._stored: set[Tuple[str, str]] = set()
        self._names: Dict[str, str] = {}
        self._load_acks()
        self._load_rows()

    # -- storage -------------------------------------------------------------------------
    def _load_acks(self) -> None:
        if self.ack_path is None or not self.ack_path.is_file():
            return
        try:
            data = json.loads(self.ack_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("desk ledger: ignoring unreadable %s", self.ack_path)
            return
        if not isinstance(data, dict):
            return
        order = data.get("order")
        names = data.get("names") if isinstance(data.get("names"), dict) else {}
        if not isinstance(order, dict):
            return
        for raw_alias, ids in order.items():
            if (not isinstance(raw_alias, str) or not raw_alias.strip()
                    or not isinstance(ids, list)):
                continue
            norm = raw_alias.strip().lower()
            display = names.get(raw_alias)
            if not isinstance(display, str) or not display.strip():
                display = raw_alias.strip()
            self._names[norm] = display.strip()
            current = self._order.setdefault(norm, [])
            seen = self._seen.setdefault(norm, set())
            for spool_id in ids:
                if (isinstance(spool_id, str) and spool_id.strip()
                        and len(spool_id) <= usage_mod.SPOOL_ID_CHARS
                        and spool_id not in seen):
                    current.append(spool_id)
                    seen.add(spool_id)

    def _load_rows(self) -> None:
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
            norm = str(entry.alias or "").strip().lower()
            if not norm:
                continue
            if (norm, spool_id) in self._stored:
                continue
            self.entries.append(entry)
            self._stored.add((norm, spool_id))
            self._remember_id(norm, str(entry.alias or "").strip(), spool_id)

    def _remember_id(self, norm: str, display: str, spool_id: str) -> bool:
        """Record *spool_id* once in desk order for *norm*; True when it was new."""
        seen = self._seen.setdefault(norm, set())
        if spool_id in seen:
            return False
        seen.add(spool_id)
        self._order.setdefault(norm, []).append(spool_id)
        if display:
            self._names[norm] = display
        return True

    def _append(self, entry: usage_mod.Entry) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry.to_dict(), sort_keys=True) + "\n")
        except OSError:                                    # pragma: no cover - full disk
            logger.warning("desk ledger: could not persist %s", entry.turn_id, exc_info=True)

    def _save_acks(self) -> None:
        if self.ack_path is None:
            return
        payload = {
            "v": 1,
            "acks": self._ack_map(),
            "order": {norm: list(ids) for norm, ids in self._order.items()},
            "names": dict(self._names),
        }
        try:
            self.ack_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.ack_path.with_name(f".{self.ack_path.name}.tmp-{os.getpid()}")
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.ack_path)
        except OSError:                                    # pragma: no cover - full disk
            logger.warning("desk ledger: could not persist %s", self.ack_path, exc_info=True)

    # -- ingest --------------------------------------------------------------------------
    def ingest(self, alias: str, spool: Any) -> int:
        """Take one pulse's spool block for verified sender *alias*; return new row count.

        Unknown aliases, malformed blocks and rows are dropped (never partially trusted):
        * more than :data:`SPOOL_BATCH` rows rejects the whole block;
        * each row is decoded by :func:`usage.from_spool_row`, which validates keys, caps
          and non-negative finite numbers and rejects an embedded alias conflict;
        * dedup is first-wins per ``(verified sender, spool id)``;
        * a rejected row that still carries a valid id advances that sender's ack so the
          queue never stalls, while a replayed/stale id never moves an ack backward.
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
        norm = sender.lower()
        self._names[norm] = sender
        accepted = 0
        changed = False
        for raw in rows:
            spool_id = _identified_id(raw)
            if spool_id is None:
                logger.warning("desk ledger: dropped an unidentified row from %s", sender)
                continue
            if not self._remember_id(norm, sender, spool_id):
                continue                                   # replayed/stale id: no ack change
            changed = True
            try:
                entry = usage_mod.from_spool_row(raw, alias=sender)
            except (ValueError, TypeError) as exc:
                logger.warning("desk ledger: dropped row %s from %s: %s",
                               spool_id, sender, exc)
                continue
            key = (norm, spool_id)
            if key in self._stored:
                continue
            self._stored.add(key)
            self.entries.append(entry)
            self._append(entry)
            accepted += 1
        if changed:
            self._save_acks()
        return accepted

    # -- reading -------------------------------------------------------------------------
    def rows(self) -> List[usage_mod.Entry]:
        return list(self.entries)

    def _ack_map(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for norm, ids in self._order.items():
            if not ids:
                continue
            name = self._names.get(norm, norm)
            out[name] = ids[-1]
        return out

    def acks(self) -> Dict[str, str]:
        """Latest desk-order spool id per alias; rejected-but-identified rows included."""
        return self._ack_map()

    def cursor(self, alias: str) -> Optional[str]:
        wanted = str(alias or "").strip().lower()
        ids = self._order.get(wanted) or []
        return ids[-1] if ids else None

    def __len__(self) -> int:
        return len(self.entries)
