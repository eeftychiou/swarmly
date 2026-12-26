"""The desk's read of the shared state store and the peers' pulses (slice 2.3, #578).

The desk is a reader. It starts :class:`~swarmly.telegram.state_link.StateLink` with
``read_only=True`` -- rebuilt from the pinned snapshot like a worker, ingesting the Swarm-pulse
``STATE``/``SNAPSHOT`` lines as they arrive -- and keeps its own liveness table from the peers'
``STATUS intent=PULSE`` lines (or, with a bus, from ``refs/pulse/*``). It never beats, pins or
writes a key: 2.4 serves this view, and only an admin action (Phase 3) may write.

The desk has no peer list in ``desk.yaml``: a pulse carries its sender's swarm alias in its body,
so the table keys on that. Presence is advisory, as it is for every worker.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from swarmly.telegram.config import StateSettings
from swarmly.telegram.desk.ledger import DeskLedger
from swarmly.telegram.presence import Presence, Pulse
from swarmly.telegram.pulsebus import notes_from
from swarmly.telegram.state_link import StateLink
from swarmly.telegram.topics import TopicMap
from swarmly.telegram.wire import MessageType, parse_message

logger = logging.getLogger("swarmly.telegram.desk.state")

#: A peer silent for this long is DOWN on the desk's page (three minutes, as the fallback is).
DOWN_AFTER_SECONDS = 180.0
#: No DOWN verdict before this after the desk starts: it has not heard from anyone yet.
GRACE_SECONDS = 180.0
#: The state keys the page reads; everything else is still carried in ``values``.
_STATE_INTENTS = ("STATE", "SNAPSHOT")


class DeskChannel:
    """The small slice of :class:`AgentChannel` that ``StateLink`` reads.

    It has a bot (for the pin), the home group and a topic map learned from updates; it has no
    agent, no peers, no adapters and no write hooks, so the shared reader cannot act as a bot.
    """

    def __init__(self, config: Any, *, bot: Any = None, clock: Any = time.time) -> None:
        self.bot = bot
        self.clock = clock
        home = config.home_channel_id
        self.config = SimpleNamespace(
            identity=SimpleNamespace(alias=_alias_for(config.name), name=config.name,
                                     home_channel_id=home, role=None),
            state=StateSettings(backend="telegram", mode="shadow", heartbeat_minutes=10,
                                dir=str(config.state_dir)),
            projects={},
            adapter=SimpleNamespace(type="desk", model=None, effort=None),
            limits=SimpleNamespace(heartbeat_topic_id=0),
            bus=SimpleNamespace(enabled=False, repo=None),
            source_path=config.source_path,
            state_topic_id=getattr(config, "state_topic_id", None),
        )
        self.topics = TopicMap(None, home_chat_id=home)
        self._running_revision = ""
        self._ref_topics: Dict[str, Any] = {}
        self._models: Dict[str, Any] = {}
        self._efforts: Dict[str, Any] = {}

    def _alias_for(self, event: Any) -> str:
        """The sender's handle: the desk has no alias table. StateLink resolves a SNAPSHOT
        sender's handle to its swarm alias from published profiles before the holder check
        (#976); other metadata uses the handle."""
        handle = str(getattr(event, "author_username", "") or "").strip().lstrip("@").lower()
        return handle or str(getattr(event, "author_id", "") or "").strip().lower()

    def is_coordinator(self) -> bool:
        return False

    def is_named_coordinator(self) -> bool:
        return False

    async def _ensure_pulse_topic(self) -> Optional[int]:
        """Never opens a topic: the desk only reads the one the swarm already has."""
        configured = int(self.config.state_topic_id or 0)
        if configured > 0:
            return configured
        from swarmly.telegram.channel import PULSE_TOPIC_NAME
        home = self.config.identity.home_channel_id
        found = [thread for chat, thread, name in self.topics.entries()
                 if chat == home and name == PULSE_TOPIC_NAME]
        return min(found) if found else None


def _alias_for(name: Any) -> str:
    return str(name or "").strip().lstrip("@").lower() or "desk"


class DeskState:
    """The store and pulse view the desk serves (the page itself is 2.4)."""

    def __init__(self, config: Any, *, bot: Any = None, clock: Any = time.time,
                 store: Any = None, pulse_bus: Any = None) -> None:
        self.config = config
        self.clock = clock
        self.pulse_bus = pulse_bus
        self.channel = DeskChannel(config, bot=bot, clock=clock)
        # The desk's channel is the read-only slice StateLink uses, not an AgentChannel.
        self.link = StateLink(self.channel, clock=clock, read_only=True)  # type: ignore[arg-type]
        if store is not None:
            self.link.store = store
        now = self.clock()
        self.presence = Presence(now, down_after=DOWN_AFTER_SECONDS, grace=GRACE_SECONDS)
        self._telegram_pulses: Dict[str, Any] = {}
        state_dir = getattr(config, "state_dir", None)
        try:
            self.ledger: Optional[DeskLedger] = DeskLedger(
                Path(str(state_dir)) / "desk-ledger.jsonl" if state_dir is not None else None)
        except Exception:                              # noqa: BLE001 - a desk still serves
            logger.warning("desk: the ledger could not be opened", exc_info=True)
            self.ledger = None

    # -- lifecycle ---------------------------------------------------------------------
    async def start(self) -> None:
        """Read the store (from the pin, then the log) and, with a bus, the pulse refs."""
        if self.link.store is None:
            self.link.start()
            await self.link.wait_started()
        else:
            try:
                await self.link.store.start()
                self.link.error = ""
                self.link.refresh_quarantine()
            except Exception as exc:                   # noqa: BLE001 - a read, not a start-up
                self.link.error = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("desk: the store did not start: %s", self.link.error)
        self._trust_desk_store()
        if self.pulse_bus is not None:
            self.refresh_refs()

    def _trust_desk_store(self) -> None:
        """The desk's own store writer is its identity for project provenance (#984)."""
        from swarmly.state import keys as K
        store = getattr(self.link, "store", None)
        log = getattr(store, "log", None)
        if log is not None and hasattr(log, "desk_writers"):
            log.desk_writers.add(K.norm(str(getattr(store, "alias", "") or "desk")))

    # -- inbound -----------------------------------------------------------------------
    def on_message(self, event: Any) -> bool:
        """Take one Telegram message: a topic name, a STATE/SNAPSHOT line, or a pulse.

        Returns True when the message was the store's or a pulse (never routed by the desk).
        """
        home = self.config.home_channel_id
        if home is not None and getattr(event, "chat_id", None) != home:
            return False
        thread = getattr(event, "thread_id", None)
        name = getattr(event, "topic_name", None)
        if thread is not None and name:
            try:
                self.channel.topics.remember(event.chat_id, thread, name, current=True)
            except Exception:                          # noqa: BLE001 - a name is not the store
                logger.debug("desk: could not remember topic %s", thread, exc_info=True)
        if not getattr(event, "author_is_bot", False):
            return False
        try:
            envelope, body = parse_message(getattr(event, "text", "") or "")
        except Exception:                              # noqa: BLE001 - not machine traffic
            return False
        intent = str(envelope.intent or "").upper()
        if envelope.type == MessageType.NOTE and intent in _STATE_INTENTS:
            return self.link.on_machine(envelope, event)
        if envelope.type == MessageType.STATUS and intent == "PULSE":
            return self.on_pulse(event, body)
        return False

    def on_edited_message(self, event: Any) -> bool:
        """Note liveness from an edited ``STATUS intent=PULSE`` line; ignore all else (#964)."""
        home = self.config.home_channel_id
        if home is not None and getattr(event, "chat_id", None) != home:
            return False
        if not getattr(event, "author_is_bot", False):
            return False
        try:
            envelope, body = parse_message(getattr(event, "text", "") or "")
        except Exception:                              # noqa: BLE001 - not machine traffic
            return False
        if envelope.type == MessageType.STATUS and str(envelope.intent or "").upper() == "PULSE":
            return self.on_pulse(event, body)
        return False

    def _verified_sender_alias(self, event: Any, resolved: str = "") -> str:
        """The sender's swarm alias for ledger attribution, or "" when unverified (#701).

        Only a profile alias resolved by ``agent_for_handle`` or a configured peer counts;
        ``pulse.alias`` and the row body are never an attribution.
        """
        if resolved:
            return str(resolved).strip()
        handle = str(getattr(event, "author_username", "") or "").strip().lstrip("@").lower()
        user_id = getattr(event, "author_id", None)
        for cfg in (getattr(self.channel, "config", None), getattr(self, "config", None)):
            if cfg is None:
                continue
            resolve = getattr(cfg, "peer_alias_for", None)
            if callable(resolve) and (handle or user_id is not None):
                try:
                    found = resolve(getattr(event, "author_username", None), user_id)
                except Exception:                      # noqa: BLE001 - an unusable mapping
                    found = None
                if found:
                    return str(found).strip()
            peers = getattr(cfg, "peers", None)
            if isinstance(peers, dict):
                for alias, target in peers.items():
                    raw = str(target or "").strip()
                    if not raw:
                        continue
                    if raw.isdigit():
                        if user_id is not None and str(user_id) == raw:
                            return str(alias).strip()
                        continue
                    bare = raw.lstrip("@").lower()
                    if handle and bare == handle:
                        return str(alias).strip()
        return ""

    def spool_acks(self) -> Dict[str, str]:
        """Per-alias spool cursor map the desk publishes in its pulse (#701)."""
        return self.ledger.acks() if self.ledger is not None else {}

    def on_pulse(self, event: Any, body: Optional[str] = None) -> bool:
        """Record one ``STATUS intent=PULSE`` line (the body carries the sender's Pulse)."""
        if body is None:
            try:
                _envelope, body = parse_message(getattr(event, "text", "") or "")
            except Exception:                          # noqa: BLE001 - counted below
                body = None
        now = self.clock()
        try:
            pulse = Pulse.from_dict(json.loads(body)) if body else None
        except (ValueError, TypeError):
            pulse = None
        sender_handle = self.channel._alias_for(event)
        resolved = ""
        agent_for = getattr(self.link, "agent_for_handle", None)
        if sender_handle and callable(agent_for):
            resolved = str(agent_for(sender_handle) or "").strip()
        if pulse is None:
            # Unreadable, but still a sign of life; the alias is the sender's handle.
            self.presence.seen(resolved or sender_handle, now)
            return True
        verified = self._verified_sender_alias(event, resolved)
        if verified and self.ledger is not None and isinstance(pulse.status, dict):
            spool = pulse.status.get("spool")
            if isinstance(spool, dict):
                try:
                    self.ledger.ingest(verified, spool)
                except Exception:                  # noqa: BLE001 - one pulse, not the desk
                    logger.warning("desk: could not ingest spool rows from %s", verified,
                                   exc_info=True)
        if resolved:
            auth_alias = resolved
        elif sender_handle and pulse.alias.strip().lower() == sender_handle:
            auth_alias = pulse.alias.strip()
        else:
            auth_alias = sender_handle or pulse.alias
        if auth_alias:
            pulse = dataclasses.replace(pulse, alias=auth_alias)
        if resolved:
            key = resolved.lower()
            if not hasattr(self, "_telegram_pulses"):
                self._telegram_pulses = {}
            snap = None
            if isinstance(pulse.status, dict):
                from swarmly.telegram.snapshot import Snapshot
                try:
                    snap = Snapshot.from_dict(pulse.status)
                except ValueError:
                    snap = None
            if (snap is not None and float(pulse.at or 0.0) <= now + 60.0
                    and float(snap.at or 0.0) <= now + 60.0):
                self._telegram_pulses[key] = (float(now), snap)
            else:
                self._telegram_pulses.pop(key, None)
        self.presence.note(pulse, seen_at=now)
        return True

    # -- pulses from the bus -----------------------------------------------------------
    def note_pulses(self, pulses: Dict[str, Any]) -> int:
        """Feed ``refs/pulse/*`` records into the liveness table; returns how many counted."""
        return notes_from(pulses, self.presence, now=self.clock(),
                          skip=[self.channel.config.identity.alias])

    def refresh_refs(self) -> int:
        """Read the pulse refs, when the desk has a bus; a failure is not fatal."""
        if self.pulse_bus is None:
            return 0
        try:
            return self.note_pulses(self.pulse_bus.read() or {})
        except Exception:                              # noqa: BLE001 - a pulse is advisory
            logger.warning("desk: could not read the pulse refs", exc_info=True)
            return 0

    # -- the view ----------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """The store facts and the liveness table, JSON-ready, as one reader sees them."""
        store = self.link.store
        if store is None or not getattr(store, "ready", False):
            return {"ready": False, "position": 0, "hash": "", "values": {}, "lease": None,
                    "quarantine": {}, "pulses": self.pulse_view()}
        lease = store.lease()
        return {
            "ready": True,
            "position": store.log.last_pos,
            "hash": store.state_hash(),
            "values": {key: store.read(key) for key in store.keys()},
            "lease": {"holder": lease.holder, "term": lease.term,
                      "expires_at": lease.expires_at, "since": lease.since},
            "quarantine": {alias: dict(record) for alias, record in
                           (self.link.quarantine or {}).items()},
            "pulses": self.pulse_view(),
        }

    # -- the page's inputs (2.4) -------------------------------------------------------
    def store_ready(self) -> bool:
        store = self.link.store
        return bool(store is not None and getattr(store, "ready", False))

    def schedules(self) -> Optional[List[Any]]:
        """The shared admin schedules, read-only; None when the store is not ready."""
        store = self.link.store
        if store is None or not getattr(store, "ready", False):
            return None
        from swarmly.state import schedules as schedules_mod
        try:
            return list(schedules_mod.list_schedules(store))
        except Exception:                          # noqa: BLE001 - a page/status view
            logger.warning("desk: could not read the schedules", exc_info=True)
            return None

    def snapshots(self, now: Optional[float] = None) -> List[Any]:
        """Every peer's pulse snapshot, as the page's bot cards read them."""
        from swarmly.telegram.snapshot import Snapshot
        moment = self.clock() if now is None else now
        rows: List[Any] = []
        for alias, peer in sorted(self.presence.peers.items()):
            if peer.snapshot:
                try:
                    rows.append(Snapshot.from_dict({**dict(peer.snapshot), "alias": str(alias)}))
                    continue
                except (ValueError, TypeError):
                    logger.warning("desk: unreadable snapshot from %s", alias)
            rows.append(Snapshot(alias=alias, state=self.presence.status(alias, moment),
                                 at=peer.last_seen, term=peer.term, rev=peer.rev))
        return rows

    def usage(self) -> Dict[str, Dict[str, Any]]:
        """What each peer last reported spending: the same record a worker's page reads."""
        found: Dict[str, Dict[str, Any]] = {}
        for alias, peer in self.presence.peers.items():
            record = (peer.snapshot or {}).get("usage") or {}
            today = record.get("today")
            if today:
                found[alias] = dict(today, quota_left=record.get("quota_left"),
                                    quota_resets_at=record.get("quota_resets_at"))
        return found

    def roles(self) -> Dict[str, str]:
        return {alias: peer.role for alias, peer in self.presence.peers.items() if peer.role}

    def lease(self) -> Any:
        store = self.link.store
        return store.lease() if store is not None and getattr(store, "ready", False) else None

    def owed(self) -> List[Any]:
        try:
            return list(self.link.owed_from_store())
        except Exception:                              # noqa: BLE001 - a page, not /owed
            logger.warning("desk: the owed table is not readable", exc_info=True)
            return []

    def quarantine_view(self) -> Dict[str, Dict[str, Any]]:
        """Active quarantine records via ``webui.fold_quarantine_view`` with full verification (#951)."""
        from swarmly.telegram import admin_release, webui
        shared = getattr(self.link, "quarantine", None) or {}
        releases = getattr(self.link, "quarantine_releases", None) or {}
        public_key = str(
            getattr(self.config, "admin_public_key", "")
            or getattr(getattr(self.channel.config, "security", None), "admin_public_key", "")
            or ""
        ).strip()
        desk_alias = str(getattr(self.config, "name", "") or "").strip().lower()
        channel_verify = getattr(self.channel, "_quarantine_verified", None)
        now = float(self.clock())
        digest_vouchers: Dict[str, set[str]] = {}
        for voucher, entry in list(getattr(self, "_telegram_pulses", {}).items()):
            receipt_at, snap = entry
            ttl = min(max(DOWN_AFTER_SECONDS, float(getattr(snap, "every", 0.0) or 0.0) * 3.0),
                      3.0 * DOWN_AFTER_SECONDS)
            if now - float(receipt_at) > ttl:
                continue
            if float(getattr(snap, "at", 0.0) or 0.0) > now + 60.0:
                continue
            for digest in (getattr(snap, "quarantined", ()) or ()):
                digest_vouchers.setdefault(digest, set()).add(voucher)
        matched_vouchers: Dict[str, List[str]] = {}

        def _verify(alias: str, record: Any) -> bool:
            if callable(channel_verify):
                return bool(channel_verify(alias, record))
            if webui.verify_quarantine_record(
                    alias, record, desk_alias=desk_alias, allow_peer_inbound=False):
                return True
            if not webui.verify_quarantine_record(
                    alias, record, desk_alias=desk_alias, allow_peer_inbound=True):
                return False
            alias_l = str(alias or "").strip().lower()
            writer = str((record or {}).get("_writer") or "").strip().lower()
            digest = webui.quarantine_vouch_digest(
                alias_l, record.get("event"), record.get("chat_id"),
                record.get("message_id"), record.get("sender_id"),
                record.get("evidence"), reason=record.get("reason") or "honeytoken")
            vouchers = {v for v in digest_vouchers.get(digest, ())
                        if v != alias_l and v != writer}
            if not vouchers:
                return False
            matched_vouchers[alias_l] = sorted(vouchers)
            return True

        def _released(record: Any, alias: str) -> bool:
            ev = str((record or {}).get("event") or "").strip()
            if not ev:
                return False
            rel = releases.get(ev)
            return bool(isinstance(rel, dict) and admin_release.verify_release(
                rel, ev, public_key, alias=str(alias or "").strip().lower()))

        folded = webui.fold_quarantine_view(
            shared,
            released_fn=_released,
            verify_fn=_verify,
        )
        for alias_k, rec in folded.items():
            v = matched_vouchers.get(str(alias_k).strip().lower())
            if v:
                rec["_vouchers"] = v
            else:
                rec.pop("_vouchers", None)
        return folded

    def admin_inbox_topic_id(self) -> Optional[int]:
        """Bound Admin inbox topic id from the store or config (#951)."""
        from swarmly.state import keys as K
        store = getattr(self.link, "store", None)
        if store is not None and getattr(store, "ready", False):
            raw = store.read(K.ADMIN_INBOX)
            if isinstance(raw, dict):
                try:
                    tid = int(raw.get("thread_id") or 0)
                    if tid > 0:
                        return tid
                except (TypeError, ValueError):
                    pass
        cfg_tid = int(getattr(getattr(self.channel.config, "limits", None),
                              "admin_inbox_topic_id", 0) or 0)
        return cfg_tid if cfg_tid > 0 else None

    def projects(self) -> List[Dict[str, Any]]:
        """The effective projects from the desk's read-only store (#596).

        ``desk.yaml`` has no ``projects:`` section by design; the store's ``project/<key>``
        records are the effective set, exactly the records the workers route by. A record's
        ``state`` (active/paused/archived) is carried through, so a store ``archived`` wins
        over any stale config a worker still has.
        """
        from swarmly.telegram.projects import effective_project_views, read_store_projects
        try:
            return effective_project_views(self.channel.config,
                                           read_store_projects(self.link.store))
        except Exception:                          # noqa: BLE001 - a page without projects
            logger.warning("desk: the projects are not readable", exc_info=True)
            return []

    def topics_admin_needed(self) -> set:
        """Topic ids the workers published as needing the admin (#1022).

        The desk does not hold the workers' approval cards, topic cards or inbox links; each
        worker publishes the derived topic ids in its own ``agent/<alias>/admin-needed``
        key. Display only: a bad key is skipped and never becomes an authority.
        """
        store = getattr(self.link, "store", None)
        if store is None or not getattr(store, "ready", False):
            return set()
        needed = set()
        try:
            keys = list(store.keys("agent/"))
        except Exception:                          # noqa: BLE001 - page still serves
            return set()
        for key in keys:
            if not str(key).endswith("/admin-needed"):
                continue
            try:
                record = store.read(key)
            except Exception:                      # noqa: BLE001 - one bad key is skipped
                continue
            rows = record.get("topics") if isinstance(record, dict) else None
            if not isinstance(rows, (list, tuple)):
                continue
            for tid in rows:
                if isinstance(tid, int) and not isinstance(tid, bool):
                    needed.add(tid)
        return needed

    def registry(self, now: Optional[float] = None, *,
                 projects: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """The grouped Topics panel; *projects* lets one request reuse its project read."""
        from swarmly.telegram import webui
        moment = self.clock() if now is None else now
        running: set = set()
        try:
            snapshots = self.snapshots(now=moment)
        except Exception:                              # noqa: BLE001 - a view, not authority
            snapshots = []
        for snap in snapshots:
            try:
                if snap.is_stale(moment):
                    continue
            except Exception:                          # noqa: BLE001
                pass
            state = str(getattr(snap, "state", "") or "").strip().lower()
            for turn in getattr(snap, "turns", ()) or ():
                if isinstance(turn, (tuple, list)) and turn and turn[0]:
                    running.add(str(turn[0]).strip().lower())
            if state in ("busy", "stuck") and getattr(snap, "topic", ""):
                running.add(str(getattr(snap, "topic")).strip().lower())
        return webui.registry_panel(now=moment, store=self.link.store,
                                    stall_seconds=float("inf"),
                                    projects=self.projects() if projects is None else projects,
                                    home_chat_id=self.config.home_channel_id,
                                    owed=self.owed(),
                                    needs_admin=self.topics_admin_needed(),
                                    running=running)

    def pulse_view(self) -> Dict[str, Dict[str, Any]]:
        now = self.clock()
        return {alias: {"status": self.presence.status(alias, now),
                        "last_seen": peer.last_seen,
                        "term": peer.term,
                        "rev": peer.rev,
                        "frozen": peer.frozen,
                        "snapshot": peer.snapshot}
                for alias, peer in sorted(self.presence.peers.items())}
