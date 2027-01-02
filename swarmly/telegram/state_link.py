"""The transport's link to the shared state store (topic registry).

``state.backend: telegram`` in ``config.yaml`` turns it on, and the store is then the swarm's
record -- the lease, the owed table, the topics and their links (#472 removed the flags that
used to keep a shadow side of each):

* each bot writes a heartbeat key (``probe/<alias>/beat``) every ``state.heartbeat_minutes``,
  carrying its revision and the state hash it sees;
* the lease holder renews the store's lease and publishes the pinned snapshot;
* ``/state@bot`` shows what the store looks like from that bot, and the hashes of every bot's
  last heartbeat, which must agree.

A failure is logged and swallowed: the store must never stop the transport. A bot with no store
at all keeps the gitbus paths, which is what ``state.backend: off`` means.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from swarmly.state import keys as K
from swarmly.state.telegram_store import Pinned, Posted, TelegramIO, TelegramStore
from swarmly.telegram.group_pacer import PRIORITY_BULK, PRIORITY_LEASE

if TYPE_CHECKING:  # pragma: no cover
    from swarmly.telegram.channel import AgentChannel, ChannelEvent
    from swarmly.telegram.wire import Envelope

logger = logging.getLogger("swarmly.telegram.state_link")

#: Distinguishes a reply applied by its own coordinator from a decoded request (#1083).
_OWN_DESIGN_GATE = object()


@contextlib.contextmanager
def _api_kind(kind: str):
    """Label the Bot API calls made inside this block for the #704 counter."""
    try:
        from swarmly.telegram import api_watch
        manager = api_watch.call_kind(kind)
    except Exception:                              # noqa: BLE001 - watching is optional
        yield
        return
    with manager:
        yield


#: The store lease's time to live, as today's lease.
LEASE_TTL_SECONDS = 600.0
#: A GitHub issue/PR URL in a registry link (#910).
_GITHUB_URL = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/(\d+)", re.I)
#: A new snapshot at most this often, unless many writes piled up since the last one: each
#: is a message and a pin in Swarm pulse.
SNAPSHOT_EVERY_SECONDS = 900.0
SNAPSHOT_AFTER_OPS = 25
#: Telegram's flood control: wait what it asks, this many times, before giving up.
RETRIES = 3

def _item_of_link(link: Any) -> str:
    """The ``#N`` a work link names, or "" (a folder, a task or an unnumbered link names none).

    An owed row is keyed by the item, so a phase becomes a row fact only when the link can be
    named; the identity rules live in one place, :func:`swarmly.telegram.owed.item_of`.
    """
    from swarmly.telegram.owed import item_of
    return item_of(getattr(link, "title", "")) or item_of(getattr(link, "ref", ""))


def _date(message: Any) -> float:
    date = getattr(message, "date", None)
    if hasattr(date, "timestamp"):
        return float(date.timestamp())
    try:
        return float(date)
    except (TypeError, ValueError):
        return time.time()


def _note_pulse(channel: Any, chat: int, message_id: int, topic: Any) -> None:
    """Hand a Swarm pulse post to the channel's sweep (a channel double may not have one)."""
    note = getattr(channel, "note_pulse_post", None)
    if callable(note):
        note(chat, message_id, topic)


class ReadOnlyStoreError(RuntimeError):
    """A read-only reader (the desk) tried to write the store."""


class ChannelIO(TelegramIO):
    """Swarm pulse, reached through the transport's bot. Store lines are sent directly, not
    through the paced reply path: they are small, rare, and their message date is needed.

    ``read_only`` is the desk's mode: reads (the pin) work, every write refuses loudly rather
    than half-writing the swarm's record.
    """

    def __init__(self, channel: "AgentChannel", *, read_only: bool = False) -> None:
        self.channel = channel
        self.read_only = read_only
        #: >0 only inside :meth:`writable` -- the desk's one admin-action write (4.6).
        self._writer = 0
        self._write_gate = asyncio.Lock()

    def _write_guard(self) -> None:
        if self.read_only and not self._writer:
            raise ReadOnlyStoreError("this reader is read-only: the desk never writes the store")

    @contextlib.asynccontextmanager
    async def writable(self):
        """Open the write guard for one admin action (4.6), then close it again.

        Only :meth:`StateLink.admin_write` uses this, and only for ``project/`` keys. The
        gate serialises those writes, so a first action cannot still be inside it while a
        second one starts, and nothing else the desk does -- its beat, its reads -- can ride
        the window.
        """
        async with self._write_gate:
            self._writer += 1
            try:
                yield
            finally:
                self._writer -= 1

    async def _place(self) -> Any:
        chat = int(self.channel.config.identity.home_channel_id or 0)
        return chat, await self.channel._ensure_pulse_topic()

    def _pacer(self) -> Any:
        return getattr(self.channel, "_group_pacer", None)

    @staticmethod
    def _priority(text: str) -> int:
        """Lease writes go ahead of status posts; other state posts are bulk traffic (#1038)."""
        try:
            from swarmly.telegram.wire import parse_message
            envelope, _body = parse_message(text or "")
            ref = str(envelope.ref or "")
        except Exception:                              # noqa: BLE001 - unknown is bulk
            ref = ""
        return PRIORITY_LEASE if ref == "lease" or ref.startswith("lease/") else PRIORITY_BULK

    async def _call(self, method: Any, *, priority: int = PRIORITY_BULK,
                    **kwargs: Any) -> Any:
        """One Bot API call under the shared pacer, waiting out flood control."""
        pacer = self._pacer()
        for attempt in range(RETRIES + 1):
            if pacer is not None:
                await pacer.acquire(priority)
            try:
                return await method(**kwargs)
            except Exception as exc:                   # noqa: BLE001 - re-raised below
                wait = getattr(exc, "retry_after", None)
                if not isinstance(wait, (int, float)) or isinstance(wait, bool) \
                        or attempt == RETRIES:
                    raise
                wait_s = float(wait) + 0.5
                logger.info("state: Telegram asks to wait %ss", wait)
                if pacer is not None:
                    pacer.note_flood(wait_s)
                else:
                    await asyncio.sleep(wait_s)
        raise RuntimeError("unreachable")

    async def _pulse_place(self) -> Any:
        """Where the store posts: Swarm pulse only. With no pulse topic known yet (deleted,
        and not reopened) nothing is posted -- never General (live, 26 Oct)."""
        chat, topic = await self._place()
        if topic is None:
            raise RuntimeError("no Swarm pulse topic yet; the coordinator opens one")
        return chat, topic

    async def _post(self, method: Any, chat: int, topic: int, *,
                    priority: int = PRIORITY_BULK, **kwargs: Any) -> Any:
        try:
            with _api_kind("state"):
                return await self._call(method, priority=priority,
                                        chat_id=chat, message_thread_id=topic, **kwargs)
        except Exception as exc:                       # noqa: BLE001 - re-raised
            if "thread not found" in str(exc).lower():
                gone = getattr(self.channel, "pulse_topic_gone", None)
                if callable(gone):
                    gone(chat, topic)
            raise

    async def post_line(self, text: str) -> Posted:
        self._write_guard()
        chat, topic = await self._pulse_place()
        sent = await self._post(self.channel.bot.send_message, chat, topic,
                                priority=self._priority(text), text=text,
                                disable_notification=True, disable_web_page_preview=True,
                                parse_mode=None)
        _note_pulse(self.channel, chat, int(sent.message_id), topic)
        return Posted(int(sent.message_id), _date(sent))

    async def post_file(self, name: str, data: bytes, caption: str) -> Posted:
        self._write_guard()
        from aiogram.types import BufferedInputFile
        chat, topic = await self._pulse_place()
        sent = await self._post(self.channel.bot.send_document, chat, topic,
                                priority=self._priority(caption),
                                document=BufferedInputFile(data, name), caption=caption,
                                disable_notification=True, parse_mode=None)
        # Kept while it is the pinned snapshot; swept once a newer one replaces it.
        _note_pulse(self.channel, chat, int(sent.message_id), topic)
        return Posted(int(sent.message_id), _date(sent))

    async def pin(self, message_id: int) -> None:
        self._write_guard()
        chat, _ = await self._place()
        with _api_kind("state"):
            await self._call(self.channel.bot.pin_chat_message, priority=PRIORITY_BULK,
                             chat_id=chat, message_id=message_id,
                             disable_notification=True)

    async def unpin(self, message_id: int) -> None:
        self._write_guard()
        chat, _ = await self._place()
        with _api_kind("state"):
            await self._call(self.channel.bot.unpin_chat_message, priority=PRIORITY_BULK,
                             chat_id=chat, message_id=message_id)

    async def pinned(self) -> Optional[Pinned]:
        chat, _ = await self._place()
        got = await self.channel.bot.get_chat(chat)
        message = getattr(got, "pinned_message", None)
        if message is None:
            return None
        document = getattr(message, "document", None)
        bot = self.channel.bot

        async def read() -> bytes:
            if document is None:
                return b""
            buffer = await bot.download(document.file_id, destination=io.BytesIO())
            return buffer.getvalue()
        caption = getattr(message, "caption", None) or getattr(message, "text", None) or ""
        return Pinned(int(message.message_id), str(caption), read)


class StateLink:
    """One bot's store, or -- with ``read_only`` -- the desk's read of the same store."""

    def __init__(self, channel: "AgentChannel", *, clock: Any = time.time,
                 read_only: bool = False) -> None:
        self.channel = channel
        self.clock = clock
        #: The desk's mode: the store is read, never written (no beat, no pin, no snapshot).
        self.read_only = read_only
        settings = getattr(channel.config, "state", None)
        self.backend = str(getattr(settings, "backend", "off") or "off").lower()
        self.mode = str(getattr(settings, "mode", "shadow") or "shadow").lower()
        self.beat_seconds = 60.0 * float(getattr(settings, "heartbeat_minutes", 10) or 10)
        #: #472 (phase 9c): the store's lease, its owed table, the topics' links and the
        #: registry's routing are the only behaviour -- there is no shadow or legacy side
        #: left to name, so these are facts about the backend, not settings.
        self.lease_mode = "store" if self.backend == "telegram" else "off"
        self.owed_mode = "store" if self.backend == "telegram" else "off"
        self._last_github = float("-inf")
        #: When each work link (by its URL) was last asked about: the check's cap goes to the
        #: links asked about longest ago, so no link waits behind 30 that never close (review).
        self._github_checked: Dict[str, float] = {}
        #: Topics deleted here: no notice is routed to them, whatever their record says, until
        #: the lease holder's write marks the record closed for everyone (review).
        self._gone: Set[int] = set()
        #: Topics Telegram refused a post to as closed: no notice is routed to them until a
        #: message is seen there again (a closed topic can be reopened).
        self._closed: Set[int] = set()
        self.store: Optional[TelegramStore] = None
        #: The store's quarantine records: alias -> record (#559). A local overlay (a DM-borne
        #: hit) lives on the channel, not here.
        self.quarantine: Dict[str, Dict[str, Any]] = {}
        #: Admin-signed release records by event (#676): only valid signatures for the key's
        #: own event are kept; every reader's quarantine fold ignores the rest.
        self.quarantine_releases: Dict[str, Dict[str, Any]] = {}
        self.error = ""
        self._last_beat = float("-inf")
        #: When this bot last rebuilt itself from the pin because a peer disagreed (#477).
        self._last_resync = float("-inf")
        #: The last such rebuild, as the beat said it, and when: `/state` shows the receipt a
        #: deploy is checked with -- a log line nobody reads is not a receipt (review).
        self._last_divergence = ""
        self._last_divergence_at = float("-inf")
        self._last_snapshot = float("-inf")
        self._starting: Optional[asyncio.Task] = None
        from swarmly.telegram.registry_shadow import RegistryShadow
        self.registry = RegistryShadow(channel, clock=clock)
        #: Every read-modify-write of a topic record in this process holds this: the beat's
        #: registry pass and a recorded LINK line or /link would otherwise both build on one
        #: read and the later write would drop the other's change (review, phase 5).
        self.topic_lock = asyncio.Lock()
        #: One lease holder pass applies a non-holder coordinator's requests at a time (#979).
        self._request_lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self.backend == "telegram"

    def start(self) -> None:
        """Begin reading the store, in the background."""
        if not self.enabled or self.store is not None:
            return
        from swarmly.telegram.channel import _state_file
        self.store = TelegramStore(self.channel.config.identity.alias,
                                   ChannelIO(self.channel, read_only=self.read_only),
                                   clock=self.clock, cache=_state_file(self.channel.config,
                                                                       "state"))
        self.configure_project_provenance()
        self._starting = asyncio.get_running_loop().create_task(self._start())

    def configure_project_provenance(self) -> None:
        """Give the store's project fold the trusted setup writers from local config (#984).

        Only members whose configured role list includes ``coordinator`` are trusted for
        the first (bootstrap) record write; reviewers, developers and every other role are
        not, and the trusted set never overrides the live record's shared coordinators or
        stand-in on a replacement.
        """
        from swarmly.state import keys as K
        store = getattr(self, "store", None)
        log = getattr(store, "log", None)
        if log is None or not hasattr(log, "project_setup_writers"):
            return
        projects = getattr(getattr(self.channel, "config", None), "projects", None) or {}
        setup: Dict[str, Set[str]] = {}
        for key, project in projects.items():
            members = getattr(project, "members", None) or {}
            allowed: Set[str] = set()
            for alias, spec in members.items():
                roles = (spec or {}).get("roles") if isinstance(spec, dict) else None
                if isinstance(roles, str):
                    roles = [roles]
                role_list = [str(role).strip().lower() for role in roles or []
                             if str(role).strip()]
                if "coordinator" in role_list:
                    allowed.add(K.norm(str(alias).lstrip("@")))
            if allowed:
                setup[str(key)] = allowed
        if setup:
            target = log.project_setup_writers
            for key, aliases in setup.items():
                target.setdefault(key, set()).update(aliases)

    async def wait_started(self) -> None:
        """Wait for the background ``start()`` read; a no-op for an injected store."""
        task = self._starting
        if task is not None:
            await task

    async def _start(self) -> None:
        assert self.store is not None
        try:
            await self.store.start()
            self.error = ""
            if not self.read_only:
                await self.ensure_legacy_approvals()
                # These two put the store's record into this bot's local files/router; a
                # reader (the desk) has neither and must not write either (#588 review).
                self.sync_approvals(self.store)
                self.sync_admin_inbox(self.store)
                self.sync_projects(self.store)
            self.refresh_quarantine()
            restore = getattr(self.store, "restore_from_cache", None)
            if (not self.read_only
                    and getattr(self.store, "snapshot_message", None) is None
                    and callable(restore)):
                try:
                    if await restore():
                        logger.info("state: the newest pin was not a snapshot; published a "
                                    "fresh snapshot")
                except Exception:                  # noqa: BLE001 - never fail the start
                    logger.warning("state: could not publish a fresh snapshot at start",
                                   exc_info=True)
            logger.info("state: ready at position %s, hash %s", self.store.log.last_pos,
                        self.store.state_hash())
            # #851: messages held while the store was loading can now be routed again.
            notify = getattr(self.channel, "_on_state_ready", None)
            if callable(notify):
                try:
                    notify()
                except Exception:                  # noqa: BLE001 - a hook must not fail start
                    logger.warning("state: the ready hook failed", exc_info=True)
        except Exception as exc:                       # noqa: BLE001 - shadow: never fatal
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("state: the store did not start: %s", self.error)

    # -- inbound ---------------------------------------------------------------------------
    def on_machine(self, envelope: "Envelope", event: "ChannelEvent") -> bool:
        """A STATE or SNAPSHOT message from a peer; True if the store took it."""
        if self.store is None:
            return False
        raw = event.raw
        document = getattr(raw, "document", None)
        read = None
        if document is not None:
            bot = self.channel.bot

            async def read() -> bytes:
                buffer = await bot.download(document.file_id, destination=io.BytesIO())
                return buffer.getvalue()
        intent = str(getattr(envelope, "intent", "") or "").upper()
        author = self.channel._alias_for(event)
        # #984: the desk's store messages come from the desk bot's own Telegram account; map
        # its configured user id to the writer alias its local store uses, so the project
        # provenance rule accepts the desk's project-record writes on every worker.
        try:
            from swarmly.state import keys as _K
            desk = getattr(getattr(self.channel, "config", None), "desk", None)
            desk_id = getattr(desk, "user_id", None)
            if desk_id is not None and event.author_id is not None \
                    and int(desk_id) == int(event.author_id):
                log = getattr(self.store, "log", None)
                if log is not None and hasattr(log, "desk_writers"):
                    log.desk_writers.add(_K.norm(str(author or '').lstrip('@')))
        except (TypeError, ValueError):
            pass
        took = self.store.ingest(message_id=int(event.message_id or 0), date=_date(raw),
                                 author=author, text=event.text or "", read_file=read)
        self.refresh_quarantine()
        if took:
            self.sync_projects(self.store)
            # #1067: a moved/ended build record stops this bot's running build turn.
            hook = getattr(self.channel, "sync_build_turns", None)
            if callable(hook) and getattr(self.channel, "_turn_builds", None):
                self._spawn(hook(refresh=True))
            if intent == "SNAPSHOT":
                # #962: take the snapshot file this line carries, or re-read the repaired
                # pin; a cacheless reader heals even while another pin hides it.
                self._spawn(self._take_snapshot(event, read))
        return took

    async def _take_snapshot(self, event: "ChannelEvent", read: Any) -> None:
        """Apply a live SNAPSHOT line: its own file first, else the pin it announces."""
        store = self.store
        if store is None:
            return
        starting = self._starting
        if starting is not None and not starting.done():
            try:
                await starting                    # do not race the start-up read
            except Exception:                      # noqa: BLE001 - the start-up logged it
                pass
        message_id = int(getattr(event, "message_id", 0) or 0)
        adopted = False
        if read is not None and message_id > 0:
            try:
                data = await read()
            except Exception:                      # noqa: BLE001 - fall back to the pin
                logger.warning("state: could not read the SNAPSHOT message %s",
                               message_id, exc_info=True)
                data = b""
            roster = self._known_roster()
            sender = self._snapshot_sender_alias(event)
            adopted = bool(data) and store.adopt_snapshot(
                message_id, data, sender, known_members=roster)
        if not adopted:
            try:
                await store.refresh()
            except Exception:                      # noqa: BLE001 - a read, not a start-up
                logger.warning("state: the snapshot line could not be applied", exc_info=True)
                return
        self.error = ""
        self.refresh_quarantine()
        if not self.read_only:
            self.sync_approvals(store)
            self.sync_admin_inbox(store)
        self.sync_projects(store)
        if adopted:
            logger.info("state: adopted snapshot message %s (position %s)",
                        message_id, store.log.last_pos)

    def _snapshot_sender_alias(self, event: "ChannelEvent") -> str:
        """The SNAPSHOT sender's swarm alias from verified data, else "" to refuse (#976).

        A worker's channel already maps a peer to its configured alias; the desk's returns
        the Telegram handle. Resolve that handle through the agents' published profiles (a
        unique match only), then the configured peers by handle or numeric id (never by an
        alias name, which a bot could choose as its username), then the bot's own identity.
        An unknown or ambiguous sender returns "" and the snapshot falls back to the pin.
        """
        handle = self._bare(getattr(event, "author_username", ""))
        user_id = getattr(event, "author_id", None)
        aliases = self._profile_aliases_for_handle(handle)
        if len(aliases) > 1:
            logger.warning("state: SNAPSHOT sender handle %r is ambiguous (%s); refusing",
                           handle, ", ".join(sorted(aliases)))
            return ""
        if len(aliases) == 1:
            return next(iter(aliases.values()))
        peers = getattr(getattr(self.channel, "config", None), "peers", None)
        if isinstance(peers, dict):
            for alias, target in peers.items():
                raw = str(target or "").strip()
                if not raw or not str(alias or "").strip():
                    continue
                if raw.isdigit():
                    if user_id is not None and str(user_id) == raw:
                        return str(alias).strip()
                    continue
                if handle and self._bare(raw) == handle:
                    return str(alias).strip()
        identity = getattr(getattr(self.channel, "config", None), "identity", None)
        if identity is not None and handle and self._bare(
                getattr(identity, "name", "")) == handle:
            alias = str(getattr(identity, "alias", "") or "").strip()
            if alias:
                return alias
        return ""

    def _profile_aliases_for_handle(self, handle: str) -> Dict[str, str]:
        """Agent profiles that publish *handle*: ``{normalized alias: alias}`` (#976)."""
        bare = self._bare(handle)
        store = self.store
        if store is None or not bare:
            return {}
        matches: Dict[str, str] = {}
        for key in store.keys("agent/"):
            if not key.endswith("/profile"):
                continue
            profile = store.read(key) or {}
            if not isinstance(profile, dict):
                continue
            alias = str(profile.get("alias") or "").strip()
            if not alias or self._bare(profile.get("handle")) != bare:
                continue
            if not K.valid(key) or K.owner(key) != K.norm(alias):
                continue                  # the body cannot claim an alias its key is not owned by
            matches.setdefault(K.norm(alias), alias)
        return matches

    def _known_roster(self) -> Set[str]:
        """Agent aliases this reader already knows as swarm members (#962 review).

        Passed to ``adopt_snapshot`` to gate a snapshot from another bot: a higher-term
        takeover needs a known member, and a reader with no lease known also needs one.
        """
        names: Set[str] = set()
        cfg = getattr(self.channel, "config", None)
        for attr in ("peers", "peer_roles"):
            table = getattr(cfg, attr, None)
            if isinstance(table, dict):
                names |= {K.norm(alias) for alias in table}
        membership = getattr(self.channel, "membership", None)
        team = getattr(membership, "team", None)
        if callable(team):
            try:
                names |= {K.norm(alias) for alias in (team() or {})}
            except Exception:                      # noqa: BLE001 - roster is best effort
                logger.debug("state: could not read the membership team", exc_info=True)
        roster = getattr(self.channel, "roster", None)
        joined = getattr(roster, "joined", None)
        if isinstance(joined, dict):
            names |= {K.norm(alias) for alias in joined}
        store = self.store
        if store is not None:
            for prefix in ("agent/", "probe/"):
                for key in store.keys(prefix):
                    parts = key.split("/")
                    if len(parts) > 1:
                        names.add(K.norm(parts[1]))
            for key in store.keys("topic/"):
                parts = key.split("/")
                if len(parts) >= 4 and parts[2] == "agent":
                    names.add(K.norm(parts[3]))
        names.discard("")
        return names

    async def on_pin_event(self, text: str = "") -> bool:
        """A pin service message: if it hid the snapshot, the lease holder repairs it (#962).

        Telegram's ``getChat`` returns only the newest pinned message (by sending date). A
        fresh snapshot posted now has a newer date and is returned again.
        """
        if self.read_only or not self.enabled:
            return False
        store = self.store
        if store is None or not store.ready or not store.holds_lease():
            return False
        from swarmly.telegram.wire import parse_message
        try:
            envelope, _body = parse_message(text or "")
            if (envelope.intent or "").upper() == "SNAPSHOT":
                return False
        except Exception:                          # noqa: BLE001 - not a store line
            pass
        try:
            restored = await store.restore_from_cache()
        except Exception:                          # noqa: BLE001 - one pin, not the beat
            logger.warning("state: could not repair a pin over the snapshot", exc_info=True)
            return False
        if restored:
            logger.info("state: a pin hid the snapshot; the holder published a fresh one")
        return restored

    def refresh_quarantine(self) -> None:
        """Rebuild the quarantine view from the store's ``quarantine/<alias>`` keys (#559)."""
        store = self.store
        if store is None:
            return
        try:
            from swarmly.telegram import admin_release, webui
            public_key = str(getattr(getattr(self.channel.config, "security", None),
                                     "admin_public_key", "") or "").strip()
            records: Dict[str, Dict[str, Any]] = {}
            for key in store.keys("quarantine/"):
                alias = K.quarantined_alias(key)
                entry = store.log.get(key)
                value = entry.value if entry is not None else None
                if alias and isinstance(value, dict):
                    records[alias.lower()] = webui.clean_quarantine_record(value, entry.writer)
            self.quarantine = records
            releases: Dict[str, Dict[str, Any]] = {}
            for key in store.keys("release/"):
                event = K.release_event(key)
                entry = store.log.get(key)
                value = entry.value if entry is not None else None
                if event and isinstance(value, dict) \
                        and admin_release.verify_release(value, event, public_key):
                    releases[event] = {**dict(value),
                                       "_writer": str(entry.writer or "").lower()}
            self.quarantine_releases = releases
        except Exception:                              # noqa: BLE001 - never kill a beat
            logger.warning("state: could not read the quarantine records", exc_info=True)
            return
        # A record that another bot wrote and then deleted before the next view would never
        # become sticky on this bot: hand the channel every value the log held, oldest first
        # (#570 review).
        remember = getattr(self.channel, "_remember_quarantine_history", None)
        if callable(remember):
            try:
                remember(self.quarantine_history())
            except Exception:                          # noqa: BLE001 - never kill a beat
                logger.warning("state: could not hand over the quarantine history",
                               exc_info=True)

    def quarantine_history(self) -> List[Tuple[str, Dict[str, Any], str]]:
        """Every ``quarantine/<alias>`` value this log has held, oldest first (#570 review)."""
        store = self.store
        log = getattr(store, "log", None) if store is not None else None
        if log is None:
            return []
        history: List[Tuple[str, Dict[str, Any], str]] = []
        try:
            for key, entry in (getattr(log, "base", None) or {}).items():
                alias = K.quarantined_alias(key)
                if alias and isinstance(entry.value, dict):
                    history.append((alias, entry.value, str(entry.writer or "")))
            for op in getattr(log, "ops", None) or ():
                alias = K.quarantined_alias(op.key)
                if alias and isinstance(op.value, dict):
                    history.append((alias, op.value, str(op.writer or "")))
        except Exception:                              # noqa: BLE001 - a log is not the beat
            logger.warning("state: could not read the quarantine history", exc_info=True)
            return []
        return history

    async def admin_write(self, key: str, value: Optional[Dict[str, Any]]) -> Any:
        """The desk's one write path (§10, 4.6): a project record, nothing else.

        The desk is a read-only reader by design (2.3). An admin's project action needs the
        store written, so this narrow door exists: ``project/<key>`` with one non-empty key
        segment only -- never another prefix and never a second path segment -- one write at
        a time, through the same CAS the workers use. Every other write still raises
        :class:`ReadOnlyStoreError`.
        """
        store = self.store
        if store is None or not getattr(store, "ready", False):
            raise ReadOnlyStoreError("the store is not ready")
        try:
            from swarmly.state import keys as _K
            log = getattr(store, "log", None)
            if log is not None and hasattr(log, "desk_writers"):
                log.desk_writers.add(_K.norm(str(getattr(store, "alias", "") or "desk")))
        except Exception:                              # noqa: BLE001 - provenance only
            pass
        text = str(key or "")
        segment = text[len("project/"):] if text.startswith("project/") else ""
        if not segment or "/" in segment:
            raise ReadOnlyStoreError(f"the desk may only write a project record, not {key}")
        if not self.read_only:
            return await store.write(key, value)
        io = getattr(store, "io", None)
        writable = getattr(io, "writable", None)
        if callable(writable):
            async with writable():
                return await store.write(key, value)
        return await store.write(key, value)     # an injected IO with no read-only guard

    async def write_quarantine(self, alias: str, record: Dict[str, Any]) -> bool:
        """Write ``quarantine/<alias>``. False when the store is off or the write lost."""
        store = self.store
        if store is None or not store.ready:
            return False
        try:
            result = await store.write(K.quarantine(alias), record)
        except Exception:                              # noqa: BLE001 - the caller falls back
            logger.warning("state: quarantine write failed", exc_info=True)
            return False
        if result.applied:
            self.quarantine[str(alias).lower()] = {
                **dict(record),
                "_writer": str(getattr(self.channel.config.identity, "alias", "")).lower()}
        return bool(result.applied)

    async def write_quarantine_release(self, event: str,
                                       record: Dict[str, Any]) -> bool:
        """Write an admin-signed release record under ``release/<event>`` (#676)."""
        store = self.store
        if store is None or not store.ready or not event or not isinstance(record, dict):
            return False
        try:
            result = await store.write(K.quarantine_release(event), record)
        except Exception:                              # noqa: BLE001 - the caller falls back
            logger.warning("state: quarantine release write failed", exc_info=True)
            return False
        if result.applied:
            self.quarantine_releases[str(event)] = {
                **dict(record),
                "_writer": str(getattr(self.channel.config.identity, "alias", "")).lower()}
        return bool(result.applied)

    # -- the beat --------------------------------------------------------------------------
    #: How often a diverged bot may rebuild from the pin (#477): a beat is a minute apart, and
    #: the repair is a snapshot read plus a poll -- often enough to heal, never a stampede.
    RESYNC_SECONDS = 600.0

    async def beat(self, *, now: Optional[float] = None) -> str:
        """Called from the heartbeat. Returns what it did, for the log and a test."""
        if self.read_only:
            return "read-only"
        store = self.store
        if store is None:
            return "off"
        if not store.ready:
            if self._starting is None or self._starting.done():
                self._starting = asyncio.get_running_loop().create_task(self._start())
            return "starting"
        moment = self.clock() if now is None else now
        done = []
        try:
            await store.refresh()
            self.refresh_quarantine()
            await self.ensure_legacy_approvals()
            from swarmly.telegram import handoff_holds as holds_mod
            try:
                sent = await holds_mod.deliver_ready(self.channel, store)
                if sent:
                    done.append(f"held hand-offs: {sent}")
            except Exception:                      # noqa: BLE001 - a beat never fails on it
                logger.warning("held hand-offs: delivery check failed", exc_info=True)
            if self.sync_approvals(store):
                done.append("approvals")
            if self.sync_admin_inbox(store):
                done.append("admin_inbox")
            if self.sync_projects(store):
                done.append("projects")
            events = getattr(self.channel, "_deliver_transport_events", None)
            if callable(events):
                try:
                    got = await events(now=moment)
                    if got:
                        done.append(f"transport events: {got}")
                except Exception as exc:           # noqa: BLE001 - event queue not fatal
                    logger.warning("state: transport event delivery failed: %s", exc,
                                   exc_info=True)
            for hook_name, label in (
                    ("_deliver_approval_wakes", "approval wakes"),
                    ("_deliver_home_messages", "home messages"),
                    ("_check_handover_deadlines", "handover deadlines"),
                    ("_prune_handover_notes", "handover notes"),
                    ("_cleanup_delivered_messages", "message cleanup"),
                    ("_route_requests_tick", "route requests"),
                    ("_plans_tick", "plans"),
                    ("_sync_home_cards", "home cards"),
                    ("_resend_unposted_cards", "card reposts"),
                    ("_refresh_approval_cards", "approval card results"),
                    ("_refresh_archive_cards", "archive card results"),
                    ("_retry_archive_sync_tick", "topic archive sync"),
                    ("_process_home_action_requests", "home archive requests"),
                    ("_archive_scan_tick", "archive scan"),
                    ("_refresh_topics_buttons", "topics buttons")):
                if hook_name == "_route_requests_tick" and store.holds_lease():
                    # The lease holder asks home once, after the waiting passes below
                    # created/updated every route request for this beat (#1071 batching).
                    continue
                hook = getattr(self.channel, hook_name, None)
                if not callable(hook):
                    continue
                try:
                    if hook_name in ("_deliver_approval_wakes", "_deliver_home_messages",
                                     "_check_handover_deadlines",
                                     "_route_requests_tick", "_plans_tick",
                                     "_sync_home_cards",
                                     "_resend_unposted_cards",
                                     "_refresh_approval_cards", "_refresh_archive_cards",
                                     "_retry_archive_sync_tick",
                                     "_process_home_action_requests", "_archive_scan_tick",
                                     "_refresh_topics_buttons"):
                        got = await hook(now=moment)
                    else:
                        got = await hook()
                    if got:
                        done.append(f"{label}: {got}")
                except Exception as exc:           # noqa: BLE001 - never kill a beat
                    logger.warning("state: %s failed: %s", label, exc, exc_info=True)
            try:
                cleaned = await self.cleanup_own_requests()
                if cleaned:
                    done.append(f"requests cleaned: {cleaned}")
            except Exception as exc:               # noqa: BLE001 - shadow: never fatal
                logger.warning("state: request cleanup failed: %s", exc, exc_info=True)
            holder_beat = False
            if self.lease_mode == "store" and store.holds_lease():
                holder_beat = True                      # check_lease renews the lease itself
            if holder_beat:
                fresh = sum(1 for o in store.log.ops if o.pos > store.snapshot_pos)
                due = (moment - self._last_snapshot >= SNAPSHOT_EVERY_SECONDS
                       or fresh >= SNAPSHOT_AFTER_OPS)
                if due and await store.publish_snapshot():
                    self._last_snapshot = moment
                    done.append(f"snapshot to p{store.snapshot_pos}")
                elif await store.restore_from_cache():
                    self._last_snapshot = moment
                    done.append("snapshot restored")
                try:
                    applied = await self.process_requests()
                    if applied:
                        done.append(f"requests: {applied}")
                except Exception as exc:               # noqa: BLE001 - shadow: never fatal
                    logger.warning("state: request pass failed: %s", exc, exc_info=True)
                # #990: the lease holder runs any admin schedule due now, once, on record.
                tick = getattr(self.channel, "_schedules_tick", None)
                if callable(tick):
                    try:
                        fired = await tick(now=moment)
                        if fired:
                            done.append(f"schedules: {', '.join(fired)}")
                    except Exception as exc:           # noqa: BLE001 - never fatal
                        logger.warning("state: schedule tick failed: %s", exc, exc_info=True)
                duplicate_card = getattr(self.channel, "_post_duplicate_links_card", None)
                if callable(duplicate_card):
                    try:
                        offered = await duplicate_card()
                        if offered is not None:
                            done.append("duplicate links card")
                    except Exception as exc:           # noqa: BLE001
                        logger.warning("state: duplicate-link check failed: %s", exc,
                                       exc_info=True)
                recover = getattr(self.channel, "_recover_waiting_issues", None)
                if callable(recover):
                    try:
                        opened = await recover()
                        if opened:
                            done.append(f"waiting topics: {opened}")
                    except Exception as exc:           # noqa: BLE001
                        logger.warning("state: waiting-topic recovery failed: %s", exc,
                                       exc_info=True)
                route_tick = getattr(self.channel, "_route_requests_tick", None)
                if callable(route_tick):
                    try:
                        asked = await route_tick(now=moment)
                        if asked:
                            done.append(f"route requests: {asked}")
                    except Exception as exc:           # noqa: BLE001
                        logger.warning("state: route request tick failed: %s", exc,
                                       exc_info=True)
                standins = getattr(self.channel, "_sync_topic_standins", None)
                if callable(standins):
                    try:
                        changed = await standins(now=moment)
                        if changed:
                            done.append(f"topic stand-ins: {changed}")
                    except Exception as exc:           # noqa: BLE001
                        logger.warning("state: topic stand-in sync failed: %s", exc,
                                       exc_info=True)
            if moment - self._last_beat >= self.beat_seconds:
                # The registry at the state cadence, not every heartbeat; its own failures
                # never stop the probe beat or /state's agreement check (review).
                try:
                    async with self.topic_lock:
                        written = await self.registry.sync(store)
                    if written:
                        done.append(f"registry: {len(written)} key(s)")
                except Exception as exc:               # noqa: BLE001 - shadow: never fatal
                    logger.warning("state: registry sync failed: %s", exc, exc_info=True)
                    done.append("registry failed")
                running = getattr(self, "_github_task", None)
                if store.holds_lease() and (running is None or running.done()) and \
                        moment - self._last_github >= self.GITHUB_EVERY_SECONDS:
                    # In the background: GitHub calls must never hold up the heartbeat (the
                    # silent-turn check runs right after this beat).
                    self._last_github = moment
                    self._github_task = asyncio.get_running_loop().create_task(
                        self._reconcile_logged(store))
                    done.append("github check started")
                try:
                    if await self.sync_stats(store):
                        done.append("stats")
                except Exception as exc:               # noqa: BLE001 - shadow: never fatal
                    logger.warning("state: stats sync failed: %s", exc, exc_info=True)
                rev = str(getattr(self.channel, "_running_revision", "") or "")
                await store.write(K.probe(store.alias, "beat"),
                                  {"at": round(moment), "rev": rev[:12],
                                   "pos": store.log.last_pos, "hash": store.state_hash()})
                self._last_beat = moment
                done.append("beat")
                healed = await self._resync_if_diverged(store, moment)
                if healed:
                    done.append(healed)
                    self.sync_approvals(store)
                    self.sync_admin_inbox(store)
                    self.sync_projects(store)
            # The table itself: published every heartbeat, as gitbus pushed each row at once
            # -- a debt must not wait out the state cadence to be seen.
            await self._owed_beat(store, moment, done)
            self.error = ""
        except Exception as exc:                       # noqa: BLE001 - shadow: never fatal
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            logger.warning("state: beat failed: %s", self.error)
            return "failed"
        return ", ".join(done) or "nothing to do"

    async def _resync_if_diverged(self, store: Any, moment: float) -> str:
        """Rebuild from the pin when another bot's beat says our state is not theirs (#477).

        A bot that missed a STATE line -- down while it was posted -- keeps a fold that is
        wrong for ever: a write it rejected stays rejected, and nothing in the log says so. The
        only repair is the snapshot, which is the holder's fold up to a position. Divergence
        *above* the pin cannot be repaired that way, so it is reported, not hidden.
        """
        try:
            verdicts = self.agreement()
        except Exception:                              # noqa: BLE001 - a check, not a beat
            return ""
        differs = [line for line in verdicts if " DIFFERS " in line]
        if not differs:
            return ""
        if moment - self._last_resync < self.RESYNC_SECONDS:
            return "diverged (a resync is cooling down)"
        self._last_resync = moment
        before = store.log.last_pos
        changed = await store.resync()
        logger.warning("state: state hash diverged from a peer (%s); rebuilt from the pin "
                       "at p%s (was p%s)", "; ".join(differs), store.log.last_pos, before)
        if store.log.base_pos < before:
            said = ("diverged: rebuilt from the pin at p%s (a divergence above it is not "
                    "repairable here)" % store.log.base_pos)
        elif changed:
            said = f"diverged: rebuilt from the pin at p{store.log.base_pos}"
        else:
            said = "diverged: the pin did not change this bot's state"
        self._last_divergence, self._last_divergence_at = said, moment
        return said

    # -- links and work items (phase 5) -------------------------------------------------------
    def _ops(self, thread_id: Optional[int] = None, *,
             check_duplicate: bool = True,
             approval_reasons: Optional[Dict[Tuple[str, int], str]] = None) -> Any:
        from swarmly.telegram.registry_ops import RegistryOps
        # Every path that adds work goes through the same duplicate check (#979);
        # check_duplicate stays accepted for callers that used to opt in.
        dup = lambda ref: self._open_work_topic(ref, exclude_thread_id=thread_id)
        home_chat = int(self.channel.config.identity.home_channel_id or 0)
        checker = getattr(self.channel, "_is_home_topic", None)
        is_home = (lambda tid: bool(checker(home_chat, int(tid)))
                   if callable(checker) else None)
        resolver = getattr(self.channel, "_assignment_effort_policy", None)
        project_for = getattr(self.channel, "_project_for_thread", None)
        return RegistryOps(
            self.store,
            home=home_chat,
            repo=self.registry._repo(thread_id),
            clock=self.clock,
            duplicate_owner=dup,
            is_home_topic=is_home,
            thread_id=thread_id,
            effort_resolver=resolver if callable(resolver) else None,
            config=getattr(self.channel, "config", None),
            project_resolver=(lambda: project_for(thread_id))
            if callable(project_for) else None,
            approval_reasons=approval_reasons,
        )

    # -- admin approval of GitHub items (#967 / #970) -----------------------------------
    def _approval_topic_ids(self, chat_id: int, thread_id: Optional[int]) -> Set[int]:
        known = getattr(self.channel, "_known_topic_ids", None)
        if callable(known):
            try:
                return set(known(chat_id, thread_id))
            except Exception:                      # noqa: BLE001 - a lookup is not a gate
                pass
        out: Set[int] = set()
        if thread_id is not None:
            try:
                out.add(int(thread_id))
            except (TypeError, ValueError):
                pass
        topics = getattr(self.channel, "topics", None)
        entries = getattr(topics, "entries", None)
        if callable(entries):
            for _chat, tid, _name in entries():
                if tid is not None:
                    try:
                        out.add(int(tid))
                    except (TypeError, ValueError):
                        pass
        return out

    def _approval_default_repo(self, thread_id: Optional[int]) -> str:
        """The repo a bare ``#N`` in an admin message means (the topic's project)."""
        registry = getattr(self, "registry", None)
        repo_fn = getattr(registry, "_repo", None)
        if callable(repo_fn):
            try:
                repo = repo_fn(thread_id)
                if repo:
                    return str(repo)
            except Exception:                      # noqa: BLE001
                pass
        eff = getattr(self.channel, "effective_projects", None)
        projects = eff() if callable(eff) else (
            getattr(getattr(self.channel, "config", None), "projects", None) or {})
        repos = {}
        for project in (projects.values() if isinstance(projects, dict) else ()):
            if not getattr(project, "enabled", True):
                continue
            repo = getattr(project, "repo", None)
            if repo:
                repos.setdefault(str(repo).lower(), str(repo))
        if len(repos) == 1:
            return next(iter(repos.values()))
        # An unbound topic with links all in one repo resolves bare #N the same way
        # RegistryOps.repo_for does; two repos never guess.
        store = self.store
        if thread_id is not None and store is not None and getattr(store, "ready", False):
            try:
                data = store.read(K.topic(int(thread_id))) or {}
            except Exception:                      # noqa: BLE001
                data = {}
            linked: Dict[str, str] = {}
            for link in data.get("links") or ():
                if not isinstance(link, dict) or link.get("provider") != "github":
                    continue
                match = re.match(r"^https://github\.com/([^/\s]+/[^/\s]+)/(?:issues|pull)/\d+",
                                 str(link.get("ref") or ""))
                if match:
                    linked.setdefault(match.group(1).lower(), match.group(1))
            if len(linked) == 1:
                return next(iter(linked.values()))
        return ""

    #: A GitHub creation stamp may trail or lead the host clock a few seconds; an issue
    #: filed during the answering turn still falls inside this window (#1014).
    TURN_CREATED_SKEW_SECONDS = 5.0

    def _swarm_config_logins(self) -> Set[str]:
        """The configured swarm GitHub accounts (github.login / github.logins), lower case."""
        gh = getattr(getattr(self.channel, "config", None), "github", None)
        out: Set[str] = set()
        if gh is None:
            return out
        names = [getattr(gh, "login", "")]
        names.extend(getattr(gh, "logins", None) or ())
        for name in names:
            clean = str(name or "").strip().lstrip("@").lower()
            if clean:
                out.add(clean)
        return out

    def _topic_project_repo(self, chat_id: int, thread_id: Optional[int]) -> str:
        """The repo of the project this topic belongs to ("" when the topic has no project)."""
        if thread_id is None:
            return ""
        channel = self.channel
        project = None
        owner = getattr(channel, "_project_owning_topic", None)
        if callable(owner):
            try:
                project = owner(int(chat_id), int(thread_id))
            except Exception:                      # noqa: BLE001 - unknown fails closed
                project = None
        if project is None:
            router = getattr(channel, "router", None)
            if router is not None:
                try:
                    project = router.project_for(int(chat_id), int(thread_id))
                except Exception:                  # noqa: BLE001
                    project = None
        if project is None or not getattr(project, "enabled", True):
            return ""
        return str(getattr(project, "repo", "") or "")

    @staticmethod
    def _normalise_item_meta(data: Any) -> Optional[Dict[str, Any]]:
        """Normalise a client/issue payload into author/body/created_at/is_pr, else None."""
        if data is None:
            return None
        if isinstance(data, dict):
            raw_author = data.get("author")
            if raw_author is None:
                raw_author = data.get("login") or data.get("user") or ""
            raw_body = data.get("body", "")
            raw_created = data.get("created_at", data.get("createdAt", ""))
            raw_pr = data.get("is_pr", data.get("is_pull_request"))
            if raw_pr is None and "pull_request" in data:
                raw_pr = data.get("pull_request") is not None
            raw_state = data.get("state", "")
        else:
            raw_author = getattr(data, "author", "")
            raw_body = getattr(data, "body", "")
            raw_created = getattr(data, "created_at", "") or getattr(
                data, "createdAt", "")
            raw_pr = getattr(data, "is_pr", getattr(data, "is_pull_request", False))
            raw_state = getattr(data, "state", "")
        if isinstance(raw_author, dict):
            raw_author = raw_author.get("login") or raw_author.get("username") or ""
        if not isinstance(raw_author, str) or not isinstance(raw_body, str) \
                or not isinstance(raw_created, str):
            return None
        return {
            "author": raw_author.strip().lstrip("@").lower(),
            "body": raw_body,
            "created_at": raw_created,
            "is_pr": bool(raw_pr) if isinstance(raw_pr, bool) else False,
            "state": str(raw_state or "").strip().lower(),
        }

    async def _github_item_meta(self, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """Author, body and creation time of a GitHub issue/PR; None when unreadable."""
        channel = self.channel
        client = getattr(channel, "_gh_client", None)
        if client is None:
            gh_cfg = getattr(getattr(channel, "config", None), "github", None)
            if gh_cfg is None:
                return None
            maker = getattr(channel, "_github_client", None)
            if not callable(maker):
                return None
            try:
                client = maker()
            except Exception:                      # noqa: BLE001 - fail closed
                return None
        if client is None:
            return None
        method = None
        for name in ("item_meta", "issue_meta", "issue_view"):
            fn = getattr(client, name, None)
            if callable(fn):
                method = fn
                break
        if method is None:
            return None
        try:
            if inspect.iscoroutinefunction(method):
                data = await method(repo, int(number))
            else:
                data = await asyncio.to_thread(method, repo, int(number))
        except Exception:                          # noqa: BLE001 - unreadable fails closed
            logger.debug("approvals: could not read %s#%s from GitHub", repo, number,
                         exc_info=True)
            return None
        return self._normalise_item_meta(data)

    # -- design-review gate (#1083) ------------------------------------------------------
    @staticmethod
    def _design_gate_context_for(config: Any) -> Optional[Dict[str, Any]]:
        """The gate context when *config* is a Claude coordinator with reviews on."""
        try:
            from swarmly.telegram import claude_reviews
            if not (claude_reviews.supported(config)
                    and claude_reviews.effective(config).enabled):
                return None
        except Exception:                              # noqa: BLE001 - fail closed
            logger.warning("design gate: could not read the claude_reviews setting",
                           exc_info=True)
            return None
        identity = getattr(config, "identity", None)
        claude_alias = K.norm(str(getattr(identity, "alias", "") or ""))
        if not claude_alias:
            return None
        logins: List[str] = []
        gh = getattr(config, "github", None)
        raw_logins = [getattr(gh, "login", "")] if gh is not None else []
        raw_logins.extend(getattr(gh, "logins", None) or [] if gh is not None else [])
        for raw in raw_logins:
            clean = str(raw or "").strip().lstrip("@").strip().lower()
            if clean and clean not in logins:
                logins.append(clean)
        return {"claude_alias": claude_alias, "swarm_logins": logins}

    def _design_gate_context(self) -> Optional[Dict[str, Any]]:
        """This bot's own gate context, read once per reply/request."""
        return self._design_gate_context_for(getattr(self.channel, "config", None))

    def _design_aliases(self) -> Dict[str, str]:
        """The merge-gate alias map (#1088), lower-cased, plus this bot's own alias."""
        channel = self.channel
        fn = getattr(channel, "_merge_alias_map", None)
        try:
            if callable(fn):
                raw = fn()
            else:
                from swarmly.telegram.bot_names import alias_map
                raw = alias_map(self.store, getattr(channel, "config", None))
        except Exception:                              # noqa: BLE001 - no map, no gate
            logger.warning("design gate: could not build the alias map", exc_info=True)
            raw = {}
        aliases: Dict[str, str] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                k, v = K.norm(str(key or "")), K.norm(str(value or ""))
                if k and v:
                    aliases[k] = v
        config = getattr(channel, "config", None)
        identity = getattr(config, "identity", None)
        own = K.norm(str(getattr(identity, "alias", "") or ""))
        if own:
            aliases.setdefault(own, own)
        return aliases

    @staticmethod
    def _design_field(obj: Any, name: str, default: Any = "") -> Any:
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    @classmethod
    def _design_person(cls, raw: Any) -> str:
        """The GitHub login from a comment/issue author field, never from its text."""
        if isinstance(raw, dict):
            raw = raw.get("login") or raw.get("username") or raw.get("author") or ""
        if not isinstance(raw, str):
            raw = str(raw or "")
        return raw.strip().lstrip("@").lower()

    async def _design_issue(self, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """Issue comments read from GitHub's issue view; ``None`` when unreadable."""
        channel = self.channel
        client = getattr(channel, "_gh_client", None)
        if client is None:
            maker = getattr(channel, "_github_client", None)
            if not callable(maker):
                return None
            try:
                client = maker()
            except Exception:                      # noqa: BLE001 - fail closed
                return None
        if client is None:
            return None
        view = getattr(client, "issue_view", None)
        if not callable(view):
            return None
        try:
            if inspect.iscoroutinefunction(view):
                data = await view(repo, int(number))
            else:
                data = await asyncio.to_thread(view, repo, int(number))
        except Exception:                          # noqa: BLE001 - unreadable fails closed
            logger.debug("design gate: could not read %s#%s from GitHub", repo, number,
                         exc_info=True)
            return None
        if data is None:
            return None
        raw_comments = self._design_field(data, "comments", None)
        if not isinstance(raw_comments, (list, tuple)):
            return None
        comments: List[Dict[str, str]] = []
        for raw in raw_comments:
            created = self._design_field(raw, "created_at", "")
            if not created:
                created = self._design_field(raw, "createdAt", "")
            comments.append({
                "author": self._design_person(self._design_field(raw, "author", "")),
                "body": str(self._design_field(raw, "body", "") or ""),
                "created_at": str(created or ""),
            })
        return {"comments": comments}

    async def _prefetch_design_issues(self, thread_id: Optional[int], lines: list,
                                      design_gate: Any) -> Dict[str, Any]:
        """Read the needed GitHub issues before the topic lock is taken (#1083)."""
        if not isinstance(design_gate, dict) or thread_id is None:
            return {}
        from swarmly.state.approvals import parse_github_item
        from swarmly.state.links import AssignLine, LinkLine, PhaseLine, parse_ref
        store = self.store
        raw = store.read(K.topic(int(thread_id))) if store is not None else None
        raw = raw if isinstance(raw, dict) else {}
        links = [link for link in (raw.get("links") or []) if isinstance(link, dict)]
        repo = self.registry._repo(int(thread_id))
        refs: List[str] = []
        by_id = {str(link.get("id") or "").upper(): str(link.get("ref") or "")
                 for link in links if link.get("id")}
        for link in links:
            if str(link.get("role") or "") != "work" \
                    or str(link.get("phase") or "").lower() != "design":
                continue
            if str(link.get("ref") or ""):
                refs.append(str(link.get("ref")))
        for line in lines or ():
            if not isinstance(line, (AssignLine, PhaseLine, LinkLine)):
                continue
            token = str(getattr(line, "ref", "") or "").strip()
            if token.upper().startswith("L") and token.upper() in by_id:
                token = by_id[token.upper()]
            if token:
                refs.append(token)
        seen: List[Tuple[str, int]] = []
        for token in refs:
            parsed = parse_ref(token, repo=repo or None)
            if parsed is None or parsed.provider != "github":
                continue
            item = parse_github_item(parsed.ref)
            if item is None:
                continue
            key = (str(item[0]).lower(), int(item[1]))
            if key not in seen:
                seen.append(key)
        cache: Dict[str, Any] = {}
        for owner_repo, number in seen:
            cache[f"{owner_repo}#{number}"] = await self._design_issue(owner_repo, number)
        return cache

    async def _design_assign_refusal(self, link_ref: str, provider: str,
                                     designer: str, phase_at: str,
                                     design_gate: Any,
                                     cache: Dict[str, Any]) -> str:
        """Why a developer ASSIGN is held on a design-phase item, or ``""``."""
        if not isinstance(design_gate, dict):
            return ""
        from swarmly.telegram.design_reviews import (checker_alias, match_author,
                                                     missing_checkers, norm,
                                                     required_checkers)
        from swarmly.state.approvals import parse_github_item
        from swarmly.state.links import parse_ref
        thread_id = getattr(self, "thread_id", None)
        repo_for = self.registry._repo(thread_id) if thread_id is not None else None
        parsed = parse_ref(str(link_ref or ""), repo=repo_for)
        shown = parsed.ref if parsed is not None else str(link_ref or "")
        if provider != "github" or parsed is None \
                or parsed.provider != "github":
            return (f"design gate: {shown} is not a GitHub issue; developer ASSIGN held "
                    "until the design findings are on the issue")
        item = parse_github_item(parsed.ref)
        if item is None:
            return (f"design gate: {shown} is not a GitHub issue; developer ASSIGN held "
                    "until the design findings are on the issue")
        repo, number = item
        key = f"{str(repo).lower()}#{int(number)}"
        if key not in cache:
            return (f"design gate: could not read findings for {shown}; developer ASSIGN "
                    "held until the design findings are on the issue")
        issue = cache[key]
        if issue is None:
            return (f"design gate: could not read findings for {shown}; developer ASSIGN "
                    "held until the design findings are on the issue")
        aliases = self._design_aliases()
        if not aliases:
            return (f"design gate: {shown} has no bot alias map; developer ASSIGN held "
                    "until the design findings are on the issue")
        designer_alias = match_author(designer, aliases) or norm(designer)
        if not designer_alias:
            return (f"design gate: {shown} has no recorded designer; set "
                    "`PHASE: #N design — designer @<alias>` before assigning a developer")
        config = getattr(getattr(self, "channel", None), "config", None)
        identity = getattr(config, "identity", None)
        own = str(getattr(identity, "alias", "") or "")
        claude_alias = norm(design_gate.get("claude_alias", "")) \
            or checker_alias("claude", aliases, own)
        antigravity_alias = checker_alias("antigravity", aliases, own)
        required = required_checkers(designer_alias, claude_alias=claude_alias,
                                     antigravity_alias=antigravity_alias)
        if not required:
            return (f"design gate: {shown} could not resolve its design checker; "
                    "developer ASSIGN held until the design findings are on the issue")
        missing = missing_checkers(
            required, designer=designer_alias,
            comments=issue.get("comments") or [],
            aliases=aliases, since=phase_at,
            swarm_logins=design_gate.get("swarm_logins") or ())
        if not missing:
            return ""
        names = " and ".join(alias.title() for alias in missing)
        return (f"design gate: {shown} needs findings from {names} on the issue before a "
                "developer is assigned")

    @staticmethod
    def _parse_iso_epoch(value: Any) -> Optional[float]:
        text = str(value or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}[T ]", text):
            return None
        try:
            from datetime import datetime, timezone
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.timestamp()
        except ValueError:
            return None

    @staticmethod
    def _github_items_in_lines(topic: Any, lines: list,
                               default_repo: str) -> List[Tuple[str, int]]:
        """Every GitHub (repo, number) that LINK work/tracking, ASSIGN or PHASE touches."""
        from swarmly.state.approvals import parse_github_item
        from swarmly.state.links import AssignLine, LinkLine, PhaseLine, parse_ref
        out: List[Tuple[str, int]] = []
        seen: Set[Tuple[str, int]] = set()

        def add(token: Any) -> None:
            parsed = parse_ref(str(token or "").strip(), repo=default_repo or None)
            if parsed is None or parsed.provider != "github":
                return
            item = parse_github_item(parsed.ref)
            if item is None:
                return
            key = (item[0].lower(), int(item[1]))
            if key in seen:
                return
            seen.add(key)
            out.append((item[0], int(item[1])))

        for line in lines or ():
            if isinstance(line, LinkLine):
                if str(line.role or "").lower() not in ("work", "tracking"):
                    continue
                add(line.ref)
                continue
            if not isinstance(line, (AssignLine, PhaseLine)):
                continue
            token = str(getattr(line, "ref", "") or "").strip()
            link = None
            if topic is not None:
                if token.upper().startswith("L") and hasattr(topic, "link"):
                    link = topic.link(token.upper())
                if link is None:
                    parsed = parse_ref(token, repo=default_repo or None)
                    if parsed is not None:
                        for candidate in getattr(topic, "links", []) or []:
                            if candidate.provider == "github" and candidate.ref == parsed.ref:
                                link = candidate
                                break
            if link is not None:
                add(link.ref)
            else:
                add(token)
        return out

    async def _ensure_inherited_approvals(self, topic: Any, lines: list,
                                          default_repo: str, *,
                                          reasons: Optional[Dict[Tuple[str, int], str]] = None
                                          ) -> List[Tuple[str, int]]:
        """Record inherited approval for referenced GitHub items with an approved parent."""
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.records import now_iso
        store = self.store
        if store is None or not getattr(store, "ready", False) or not lines:
            return []
        items = self._github_items_in_lines(topic, lines, default_repo)
        if not items:
            return []
        swarm = self._swarm_config_logins()
        if not swarm:
            return []
        from swarmly.state.links import LinkLine as _LinkLine, parse_ref as _parse_ref
        linked_keys: Set[Tuple[str, int]] = set()
        for line in lines or ():
            if not isinstance(line, _LinkLine) \
                    or str(line.role or "").lower() not in ("work", "tracking"):
                continue
            parsed_item = _parse_ref(str(line.ref or "").strip(),
                                     repo=default_repo or None)
            if parsed_item is None or parsed_item.provider != "github":
                continue
            found = approvals_mod.parse_github_item(parsed_item.ref)
            if found is not None:
                linked_keys.add((str(found[0]).lower(), int(found[1])))
        requests: List[Dict[str, Any]] = []
        pairs: List[Tuple[str, int]] = []
        for repo, number in items:
            if approvals_mod.is_denied(store, repo, number):
                continue
            if approvals_mod.is_approved(store, repo, number):
                continue
            meta = await self._github_item_meta(repo, number)
            if meta is None:
                continue
            author = str(meta.get("author") or "").strip().lstrip("@").lower()
            if not author or author not in swarm:
                continue
            anchor = approvals_mod.binds_in_topic_scope(
                store, topic, repo, number, body=meta.get("body") or "",
                author=author, swarm_logins=swarm, default_repo=repo,
                linked=(str(repo).lower(), int(number)) in linked_keys)
            if anchor is not None:
                pairs.append((repo, number))
                requests.append({
                    "repo": repo, "number": number,
                    "by": f"github:{meta.get('author') or ''}",
                    "source": "inherited", "at": now_iso(self.clock),
                    "inherited_from": f"{str(anchor[0]).lower()}#{int(anchor[1])}",
                })
                continue
            parents = approvals_mod.parent_refs(meta.get("body") or "")
            if not parents:
                if reasons is not None:
                    reasons[(repo.lower(), int(number))] = (
                        "body names no parent (add `Part of #<tracking>` to inherit its "
                        "approval)")
                continue
            closed_parents: List[int] = []
            unapproved_parents: List[int] = []
            for pnum in parents:
                if pnum == int(number):
                    continue
                if approvals_mod.is_approved(store, repo, pnum):
                    p_meta = await self._github_item_meta(repo, pnum)
                    if isinstance(p_meta, dict) \
                            and str(p_meta.get("state") or "").strip().lower() == "closed":
                        closed_parents.append(pnum)
                else:
                    unapproved_parents.append(pnum)
            parent = approvals_mod.inherits_approval(
                store, repo, number, body=meta.get("body") or "",
                author=author, swarm_logins=swarm, parents=parents,
                closed_parents=closed_parents)
            if parent is None:
                if reasons is not None:
                    if closed_parents:
                        plist = ", ".join(f"#{p}" for p in closed_parents)
                        noun = "parents" if len(closed_parents) > 1 else "parent"
                        verb = "are" if len(closed_parents) > 1 else "is"
                        reasons[(repo.lower(), int(number))] = (
                            f"{noun} {plist} {verb} closed "
                            "(closed parents do not pass on approval)")
                    elif unapproved_parents:
                        plist = ", ".join(f"#{p}" for p in unapproved_parents)
                        noun = "parents" if len(unapproved_parents) > 1 else "parent"
                        verb = "are" if len(unapproved_parents) > 1 else "is"
                        reasons[(repo.lower(), int(number))] = (
                            f"{noun} {plist} {verb} not approved by the admin")
                continue
            pairs.append((repo, number))
            requests.append({
                "repo": repo, "number": number,
                "by": f"github:{meta.get('author') or ''}",
                "source": "inherited", "at": now_iso(self.clock),
                "inherited_from": f"{repo.lower()}#{int(parent)}",
            })
        if not requests:
            return []
        outcomes = await approvals_mod.record_approvals(store, requests)
        done = [pair for pair, ok in zip(pairs, outcomes) if ok]
        if done:
            await self._settle_approval_waits(done)
        return done

    def _admin_work_request_event(self, event: Any) -> bool:
        """Whether *event* is a real admin Telegram message in a topic (rule 1, #1014)."""
        if event is None:
            return False
        if getattr(event, "author_is_bot", False) or getattr(event, "self_task", False) \
                or getattr(event, "from_model", False) \
                or getattr(event, "handoff_relay", False):
            return False
        if getattr(event, "thread_id", None) is None:
            return False
        home = int(getattr(self.channel.config.identity, "home_channel_id", 0) or 0)
        if home and int(getattr(event, "chat_id", 0) or 0) != home:
            return False
        checker = getattr(self.channel, "_is_admin_event", None)
        if callable(checker):
            try:
                if not checker(event):
                    return False
            except Exception:                      # noqa: BLE001 - fail closed
                return False
        else:
            is_admin = getattr(self.channel.config, "is_admin", None)
            if not callable(is_admin) or not is_admin(getattr(event, "author_id", None)):
                return False
        raw = getattr(event, "raw", None)
        if raw is not None and (
                getattr(raw, "forward_origin", None) is not None
                or getattr(raw, "forward_date", None) is not None
                or getattr(raw, "is_automatic_forward", False) or getattr(raw, "via_bot", None)):
            return False
        return True

    @staticmethod
    def _admin_request_text(event: Any) -> str:
        """The admin's own words, with any Telegram quote of another message removed."""
        text = str(getattr(event, "text", "") or "")
        raw = getattr(event, "raw", None)
        quote = getattr(raw, "quote", None) if raw is not None else None
        quoted = getattr(quote, "text", None) if quote is not None else None
        if isinstance(quoted, str) and quoted.strip():
            clean = quoted.strip()
            if text.strip() == clean:
                return ""
            if clean in text:
                text = text.replace(clean, " ")
        return text

    async def approve_turn_filed_items(self, event: Any, text: str, *,
                                       started_at: Optional[float] = None,
                                       ended_at: Optional[float] = None
                                       ) -> List[Tuple[str, int]]:
        """Approve issues a swarm account filed during the admin-request answering turn (#1014).

        Only a real admin work request in this topic qualifies.  The item must be a GitHub
        issue (not a PR), opened by a configured swarm account in this topic's own project
        repo during the turn, and must not already be denied; anything unreadable stays
        refused.
        """
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.links import parse_lines_with_refusals
        from swarmly.state.records import now_iso
        store = self.store
        if store is None or not getattr(store, "ready", False) or not (text or "").strip():
            return []
        if not self._admin_work_request_event(event):
            return []
        if not approvals_mod.is_work_request(self._admin_request_text(event)):
            return []
        chat_id = int(getattr(event, "chat_id", 0) or 0)
        thread_id = int(getattr(event, "thread_id"))
        repo = self._topic_project_repo(chat_id, thread_id)
        if not repo:
            return []
        lines, _refused = parse_lines_with_refusals(text or "")
        if not lines:
            return []
        name = ""
        topics = getattr(self.channel, "topics", None)
        if topics is not None and callable(getattr(topics, "name", None)):
            try:
                name = topics.name(chat_id, thread_id) or ""
            except Exception:                      # noqa: BLE001
                name = ""
        topic = self._ops(thread_id).topic(thread_id, name)
        items = self._github_items_in_lines(topic, lines, repo)
        if not items:
            return []
        swarm = self._swarm_config_logins()
        if not swarm:
            return []
        start = time.time() if started_at is None else float(started_at)
        end = time.time() if ended_at is None else float(ended_at)
        author_id = getattr(event, "author_id", None)
        by = f"admin:{author_id}" if author_id is not None else "admin"
        from_message = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "message_id": getattr(event, "message_id", None),
            "author_id": author_id,
        }
        pairs: List[Tuple[str, int]] = []
        requests: List[Dict[str, Any]] = []
        for repo_i, number in items:
            if str(repo_i).lower() != str(repo).lower():
                continue
            if approvals_mod.is_denied(store, repo_i, number):
                continue
            if approvals_mod.is_approved(store, repo_i, number):
                continue
            meta = await self._github_item_meta(repo_i, number)
            if meta is None or meta.get("is_pr"):
                continue
            login = str(meta.get("author") or "").strip().lower()
            if login not in swarm:
                continue
            created = self._parse_iso_epoch(meta.get("created_at"))
            if created is None:
                continue
            if created < start - self.TURN_CREATED_SKEW_SECONDS:
                continue
            if created > end + self.TURN_CREATED_SKEW_SECONDS:
                continue
            pairs.append((repo_i, number))
            requests.append({
                "repo": repo_i, "number": number, "by": by,
                "source": "admin-topic-request", "at": now_iso(self.clock),
                "from_message": from_message,
            })
        if not requests:
            return []
        outcomes = await approvals_mod.record_approvals(store, requests)
        done = [pair for pair, ok in zip(pairs, outcomes) if ok]
        if done:
            await self._settle_approval_waits(done)
        return done

    async def ensure_legacy_approvals(self) -> bool:
        """Snapshot pre-upgrade work/tracking links once (#971 point 3)."""
        from swarmly.state import approvals as approvals_mod
        try:
            return await approvals_mod.ensure_legacy_approvals(self.store)
        except Exception:                          # noqa: BLE001 - never fatal
            logger.warning("registry: could not snapshot legacy approvals", exc_info=True)
            return False

    async def _settle_approval_waits(self, pairs: Any) -> None:
        """Close approval waits for approvals just recorded (#1048); best effort."""
        cleaned: List[Tuple[str, int]] = []
        for pair in pairs or ():
            try:
                repo, number = str(pair[0] or ""), int(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if repo and number > 0:
                cleaned.append((repo, number))
        if not cleaned:
            return
        settler = getattr(getattr(self, "channel", None), "_settle_approval_waits", None)
        if not callable(settler):
            return
        try:
            await settler(cleaned)
        except Exception:                          # noqa: BLE001 - approval stays recorded
            logger.warning("registry: could not close approval waits", exc_info=True)

    async def _deliver_held_handoffs(self) -> int:
        """#1057: deliver held hand-offs whose item is now approved and assigned."""
        store = self.store
        if store is None or not getattr(store, "ready", False):
            return 0
        from swarmly.telegram import handoff_holds
        try:
            return await handoff_holds.deliver_ready(self.channel, store)
        except Exception:                          # noqa: BLE001 - retried on the beat
            logger.warning("held hand-offs: delivery failed", exc_info=True)
            return 0

    async def approve_item(self, repo: str, number: int, *, by: str = "",
                           source: str = "admin-message",
                           inherited_from: str = "") -> bool:
        """Record the admin's approval for one GitHub item (#967)."""
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.records import now_iso
        store = self.store
        if store is None or not getattr(store, "ready", False):
            return False
        try:
            ok = await approvals_mod.record_approval(
                store, repo, number, by=by, source=source,
                at=now_iso(self.clock), inherited_from=inherited_from)
        except Exception:                          # noqa: BLE001 - approval write never fatal
            logger.warning("registry: could not record approval for %s#%s", repo, number,
                           exc_info=True)
            return False
        if ok:
            await self._settle_approval_waits([(repo, number)])
            await self._deliver_held_handoffs()
        return ok

    async def approve_items(self, items: List[Tuple[str, int]], *, by: str = "",
                            source: str = "card") -> List[bool]:
        """Record the admin's approval for several GitHub items in one batched write."""
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.records import now_iso
        store = self.store
        if store is None or not getattr(store, "ready", False):
            return [False] * len(items)
        try:
            outcomes = await approvals_mod.record_approvals(store, [
                {"repo": repo, "number": number, "by": by, "source": source,
                 "at": now_iso(self.clock)}
                for repo, number in items])
        except Exception:                          # noqa: BLE001 - approval write never fatal
            logger.warning("registry: could not record approvals for %d item(s)",
                           len(items), exc_info=True)
            return [False] * len(items)
        done = [pair for pair, ok in zip(items, outcomes) if ok]
        if done:
            await self._settle_approval_waits(done)
            await self._deliver_held_handoffs()
        return outcomes

    async def deny_item(self, repo: str, number: int, *, by: str = "",
                        source: str = "card") -> bool:
        """Record the admin's Dismiss for one GitHub item (#967)."""
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.records import now_iso
        store = self.store
        if store is None or not getattr(store, "ready", False):
            return False
        try:
            return await approvals_mod.record_denial(
                store, repo, number, by=by, source=source, at=now_iso(self.clock))
        except Exception:                          # noqa: BLE001 - denial write never fatal
            logger.warning("registry: could not record denial for %s#%s", repo, number,
                           exc_info=True)
            return False

    async def mark_waiting(self, repo: str, number: int, **kwargs: Any) -> bool:
        """Mark an approved item waiting for a topic (#980)."""
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.records import now_iso
        if self.store is None or not getattr(self.store, "ready", False):
            return False
        kwargs.setdefault("at", now_iso(self.clock))
        return await approvals_mod.mark_waiting(self.store, repo, number, **kwargs)

    async def clear_waiting(self, repo: str, number: int) -> bool:
        from swarmly.state import approvals as approvals_mod
        if self.store is None or not getattr(self.store, "ready", False):
            return False
        return await approvals_mod.clear_waiting(self.store, repo, number)

    async def _clear_waiting_for_refs(self, refs: List[str]) -> None:
        from swarmly.state import approvals as approvals_mod
        from swarmly.state.approvals import parse_github_item
        if self.store is None or not getattr(self.store, "ready", False):
            return
        seen: Set[Tuple[str, int]] = set()
        for ref in refs or ():
            item = parse_github_item(ref)
            if item is None or item in seen:
                continue
            seen.add(item)
            await approvals_mod.clear_waiting(self.store, item[0], item[1])

    async def note_admin_approvals(self, text: str, chat_id: int,
                                   thread_id: Optional[int],
                                   author_id: Optional[int] = None, *,
                                   source: str = "admin-message",
                                   default_repo: Optional[str] = None,
                                   clear_only: bool = True) -> list:
        """Approve the GitHub items an admin Telegram message clearly requests (#967/#971)."""
        from swarmly.state import approvals as approvals_mod
        store = self.store
        if store is None or not getattr(store, "ready", False) or not (text or "").strip():
            return []
        repo = (self._approval_default_repo(thread_id)
                if default_repo is None else str(default_repo or ""))
        try:
            parser = (approvals_mod.parse_item_refs if clear_only
                      else approvals_mod.extract_item_refs)
            refs = parser(
                text, default_repo=repo,
                topic_ids=self._approval_topic_ids(chat_id, thread_id))
        except Exception:                          # noqa: BLE001
            logger.warning("registry: could not parse admin approval refs", exc_info=True)
            return []
        from swarmly.state.records import now_iso
        by = f"admin:{author_id}" if author_id is not None else "admin"
        at = now_iso(self.clock)
        outcomes = await approvals_mod.record_approvals(store, [
            {"repo": repo, "number": number, "by": by, "source": source, "at": at}
            for repo, number in refs])
        done = [(repo, number) for (repo, number), ok in zip(refs, outcomes) if ok]
        if done:
            await self._settle_approval_waits(done)
            await self._deliver_held_handoffs()
        return done

    async def note_admin_unapprovals(self, text: str, chat_id: int,
                                     thread_id: Optional[int],
                                     author_id: Optional[int] = None, *,
                                     source: str = "admin-message",
                                     default_repo: Optional[str] = None) -> list:
        """Record the admin's unapproval for the items a Telegram message names (#971)."""
        from swarmly.state import approvals as approvals_mod
        store = self.store
        if store is None or not getattr(store, "ready", False) or not (text or "").strip():
            return []
        repo = (self._approval_default_repo(thread_id)
                if default_repo is None else str(default_repo or ""))
        try:
            refs = approvals_mod.parse_unapproval_refs(
                text, default_repo=repo,
                topic_ids=self._approval_topic_ids(chat_id, thread_id))
        except Exception:                          # noqa: BLE001
            logger.warning("registry: could not parse admin unapproval refs", exc_info=True)
            return []
        by = f"admin:{author_id}" if author_id is not None else "admin"
        denied = []
        for repo, number in refs:
            if await self.deny_item(repo, number, by=by, source=source):
                denied.append((repo, number))
        return denied

    def _prepared_lines(self, chat_id: int, thread_id: Optional[int], text: str,
                        named: Optional[list]):
        """Parsed reply lines, peer handles and malformed refusals for one reply."""
        from swarmly.state.links import AssignLine, parse_lines_with_refusals
        lines, refused = parse_lines_with_refusals(text) if text else ([], [])
        handles = list(named or [])
        check = getattr(self.channel, "_unbound_topic", None)
        if callable(check) and check(chat_id, thread_id):
            # #884: ASSIGN is refused in a topic with no project; the channel's reply path
            # posts the "bind first" line and removes the line from the prose. Do not link
            # the target or record the assignment, and do not report a separate refusal.
            kept = [line for line in lines if not isinstance(line, AssignLine)]
            if len(kept) != len(lines):
                lines = kept
                handles = []
            if refused:
                refused = [(line, why) for line, why in refused
                           if not line.strip().upper().startswith("ASSIGN:")]
        return lines, handles, refused

    def note_reply(self, chat_id: int, thread_id: Optional[int], text: str,
                   named: Optional[list] = None) -> None:
        """The coordinator's reply in a topic: record its LINK/ASSIGN/PHASE lines (the lease
        holder only -- it alone writes topic records). The peers it names (``named``: their
        Telegram handles) are linked too: the coordinator's mention is how an agent joins a
        topic. Refused lines are reported back, never dropped quietly (#719)."""
        lines, handles, refused = self._prepared_lines(chat_id, thread_id, text, named)
        self._record_in_topic(chat_id, thread_id, lines, handles,
                              K.norm(self.channel.config.identity.alias),
                              refused=refused, reply_text=text)

    async def apply_reply_lines(self, chat_id: int, thread_id: Optional[int], text: str,
                                named: Optional[list] = None) -> Dict[str, Any]:
        """Decide a reply's LINK/ASSIGN/PHASE lines before its hand-offs are delivered (#1057).

        Returns what the decision was so the caller can hold a hand-off for a refused line:
        ``lines``, ``done``, ``refusals``, ``refused_syntax``, ``applied``,
        ``pending_request`` and ``default_repo``.
        """
        lines, handles, refused = self._prepared_lines(chat_id, thread_id, text, named)
        out: Dict[str, Any] = {
            "lines": lines, "handles": handles, "done": [],
            "refusals": [], "refused_syntax": list(refused),
            "applied": False, "pending_request": False,
            "default_repo": self._topic_project_repo(chat_id, thread_id) or "",
        }
        store = self.store
        if store is None or not getattr(store, "ready", False) or thread_id is None:
            return out
        if int(chat_id) != int(self.channel.config.identity.home_channel_id or 0):
            return out
        if not (lines or handles or refused):
            return out
        if handles and not lines and not refused:
            data = store.read(K.topic(thread_id))
            have: Set[str] = set()
            for alias in (data or {}).get("agents") or {}:
                have |= self._handles_of(alias)
            fresh = False
            for handle in handles:
                alias = self.agent_for_handle(handle)
                if alias and K.norm(alias) not in have \
                        and self._bare(handle) not in have:
                    fresh = True
                    break
            if not fresh:
                return out
        by = K.norm(self.channel.config.identity.alias)
        if not store.holds_lease():
            if self._may_coordinate_topic(chat_id, thread_id):
                await self._write_request(chat_id, int(thread_id), lines,
                                          list(handles or ()), by, refused)
                out["pending_request"] = bool(lines or refused)
            return out
        await self._apply_topic_lines(chat_id, int(thread_id), lines,
                                      list(handles or ()), by, refused,
                                      wake=True, out=out, defer_report=True,
                                      reply_text=text)
        return out

    def note_admin_mentions(self, chat_id: int, thread_id: Optional[int],
                            named: list, author_id: Optional[int]) -> None:
        """The admin named peers (their handles) in a topic: the holder links them (the
        admin's mention links an agent, as the coordinator's does)."""
        if not named:
            return
        by = f"admin:{author_id}" if author_id is not None else "admin"
        self._record_in_topic(chat_id, thread_id, [], list(named), by)

    def note_handoff_peers(self, chat_id: int, thread_id: Optional[int],
                           named: list, by: str) -> None:
        """Link peers assigned by the coordinator to the topic receiving their hand-off."""
        self._record_in_topic(chat_id, thread_id, [], list(named), by)

    @staticmethod
    def _bare(handle: Any) -> str:
        return str(handle or "").strip().lstrip("@").lower()

    def agent_for_handle(self, handle: str) -> Optional[str]:
        """The canonical alias for a bot's handle or alias, or None if unknown/ambiguous.

        Uses the one shared resolver (#1082): published profiles first, then this bot's
        configured identity and peers, then a configured peer lookup hook."""
        from swarmly.telegram.bot_names import resolve_bot
        resolved = resolve_bot(handle, store=self.store,
                               config=getattr(self.channel, "config", None))
        return resolved.alias if resolved.ok else None

    def _handles_of(self, alias: str) -> Set[str]:
        """The names an agent goes by, for comparing: its alias and its handle."""
        out = {K.norm(alias)}
        store = self.store
        profile = (store.read(K.agent(alias, "profile")) if store is not None else None) or {}
        if profile.get("handle"):
            out.add(self._bare(profile.get("handle")))
        return out

    def _may_coordinate_topic(self, chat_id: int, thread_id: Optional[int]) -> bool:
        """Whether this bot is a coordinator for this topic (even without the store lease)."""
        me = K.norm(self.channel.config.identity.alias)
        channel = self.channel
        route = getattr(channel, "routing_coordinator", None)
        # #981: a topic with its own roster is run by that roster's coordinator (or the
        # recorded stand-in) only, not by the project's other coordinator or the swarm lead.
        if thread_id is not None:
            owning = getattr(channel, "_project_owning_topic", None)
            project = None
            if callable(owning):
                try:
                    project = owning(int(chat_id), thread_id)
                except Exception:                  # noqa: BLE001
                    project = None
            if project is not None:
                resolver = getattr(channel, "_topic_roster_coordinator", None)
                assigned = ""
                if callable(resolver):
                    try:
                        assigned = resolver(project, int(chat_id), thread_id) or ""
                    except Exception:          # noqa: BLE001
                        assigned = ""
                if assigned and callable(route):
                    try:
                        who = route(int(chat_id), thread_id)
                    except Exception:              # noqa: BLE001
                        who = ""
                    return bool(who and K.norm(who) == me)
        for name in ("is_coordinator", "is_named_coordinator"):
            fn = getattr(self.channel, name, None)
            if callable(fn):
                try:
                    if fn():
                        return True
                except Exception:                  # noqa: BLE001 - conservative
                    pass
        route = getattr(self.channel, "routing_coordinator", None)
        if callable(route):
            try:
                who = route(chat_id, thread_id)
                if who and K.norm(who) == me:
                    return True
            except Exception:                      # noqa: BLE001
                pass
        named = getattr(self.channel, "named_coordinator", None)
        if callable(named):
            try:
                who = named()
                if who and K.norm(who) == me:
                    return True
            except Exception:                      # noqa: BLE001
                pass
        store = self.store
        if store is not None and thread_id is not None:
            data = store.read(K.topic(int(thread_id))) or {}
            for alias, binding in (data.get("agents") or {}).items():
                if K.norm(alias) != me or not isinstance(binding, dict):
                    continue
                if str(binding.get("role") or "").lower() == "coordinator":
                    return True
        router = getattr(self.channel, "router", None)
        if router is not None and thread_id is not None:
            try:
                project = router.project_for(chat_id, int(thread_id), include_disabled=True)
            except Exception:                      # noqa: BLE001
                project = None
            members = getattr(project, "members", None) if project is not None else None
            if isinstance(members, dict):
                for alias, spec in members.items():
                    if K.norm(alias) != me:
                        continue
                    roles = (spec.get("roles") if isinstance(spec, dict)
                             else getattr(spec, "roles", None)) or []
                    if "coordinator" in [str(r).strip().lower() for r in roles]:
                        return True
        return False

    @staticmethod
    def _encode_request_lines(lines: list) -> List[Dict[str, Any]]:
        from swarmly.state.links import (AssignLine, LinkLine, PhaseLine, SubjectLine,
                                         UnassignLine, UnlinkLine)
        rows: List[Dict[str, Any]] = []
        for line in lines:
            if isinstance(line, LinkLine):
                row = {"kind": "link", "ref": str(line.ref),
                       "role": str(line.role), "title": str(line.title or "")}
                if getattr(line, "target", 0):
                    row["target"] = int(line.target)
                rows.append(row)
            elif isinstance(line, AssignLine):
                row = {"kind": "assign", "agent": str(line.agent),
                       "ref": str(line.ref), "role": str(line.role)}
                if str(getattr(line, "effort", "") or "").strip():
                    row["effort"] = str(line.effort).strip().lower()
                if getattr(line, "target", 0):
                    row["target"] = int(line.target)
                rows.append(row)
            elif isinstance(line, UnassignLine):
                row = {"kind": "unassign", "agent": str(line.agent),
                       "ref": str(line.ref), "role": str(line.role or "")}
                if getattr(line, "target", 0):
                    row["target"] = int(line.target)
                rows.append(row)
            elif isinstance(line, PhaseLine):
                row = {"kind": "phase", "ref": str(line.ref),
                       "phase": str(line.phase)}
                if str(getattr(line, "reason", "") or "").strip():
                    row["reason"] = str(line.reason)
                if getattr(line, "target", 0):
                    row["target"] = int(line.target)
                rows.append(row)
            elif isinstance(line, UnlinkLine):
                row = {"kind": "unlink", "ref": str(line.ref)}
                if getattr(line, "target", 0):
                    row["target"] = int(line.target)
                rows.append(row)
            elif isinstance(line, SubjectLine):
                rows.append({"kind": "subject", "text": str(line.text)})
        return rows

    @staticmethod
    def _decode_request_lines(payload: Dict[str, Any]) -> Tuple[list, List[Tuple[str, str]]]:
        from swarmly.state.links import (SUBJECT_CAP, AssignLine, LinkLine, PhaseLine,
                                         SubjectLine, UnassignLine, UnlinkLine,
                                         clean_subject)
        from swarmly.state.links import describe_line
        from swarmly.state.records import LINK_ROLES, PHASES
        lines: list = []
        malformed: List[Tuple[str, str]] = []

        def read_target(row: Dict[str, Any]) -> int:
            raw = row.get("target")
            if raw in (None, "", 0, "0"):
                return 0
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return -1
            return value if value > 0 else -1

        raw_refused = payload.get("refused")
        if isinstance(raw_refused, list):
            for row in raw_refused:
                if isinstance(row, (list, tuple)) and len(row) == 2:
                    malformed.append((str(row[0]), str(row[1])))
        for row in payload.get("lines") or []:
            if not isinstance(row, dict):
                continue
            kind = str(row.get("kind") or "")
            target = read_target(row)
            if kind == "link":
                ref = str(row.get("ref") or "").strip()
                role = str(row.get("role") or "work").strip().lower()
                title = str(row.get("title") or "").strip()
                bad_ref = not ref or any(ch.isspace() for ch in ref)
                bad_title = "\n" in title or "\r" in title
                if bad_ref or role not in LINK_ROLES or bad_title or target < 0:
                    line = LinkLine(ref, role, title, max(0, target))
                    malformed.append((describe_line(line),
                                      "malformed LINK target" if target < 0 else
                                      "malformed LINK" if bad_ref or bad_title else
                                      f"unknown link role {role!r}"))
                    continue
                lines.append(LinkLine(ref, role, title, target))
            elif kind == "assign":
                from swarmly.state.links import _ASSIGN_EFFORTS
                agent = str(row.get("agent") or "").strip().lstrip("@")
                ref = str(row.get("ref") or "").strip()
                role = str(row.get("role") or "").strip().lower()
                effort = str(row.get("effort") or "").strip().lower()
                if not re.fullmatch(r"[\w.-]+", agent) or not ref \
                        or any(ch.isspace() for ch in ref) \
                        or not re.fullmatch(r"[\w-]+", role) or target < 0:
                    malformed.append((f"ASSIGN: @{agent} {ref} as {role}",
                                      "malformed ASSIGN target" if target < 0 else
                                      "malformed ASSIGN"))
                    continue
                if effort and (effort not in _ASSIGN_EFFORTS or role != "developer"):
                    why = ("effort applies only to a developer assignment"
                           if role != "developer" else
                           "unknown effort; expected one of: "
                           + ", ".join(_ASSIGN_EFFORTS))
                    malformed.append((f"ASSIGN: @{agent} {ref} as {role} effort {effort}",
                                      why))
                    continue
                lines.append(AssignLine(agent, ref, role, effort, target))
            elif kind == "unassign":
                agent = str(row.get("agent") or "").strip().lstrip("@")
                ref = str(row.get("ref") or "").strip()
                role = str(row.get("role") or "").strip().lower()
                if not re.fullmatch(r"[\w.-]+", agent) or not ref \
                        or any(ch.isspace() for ch in ref) \
                        or (role and not re.fullmatch(r"[\w-]+", role)) or target < 0:
                    malformed.append((f"UNASSIGN: @{agent} {ref}",
                                      "malformed UNASSIGN target" if target < 0 else
                                      "malformed UNASSIGN"))
                    continue
                lines.append(UnassignLine(agent, ref, role, target))
            elif kind == "phase":
                from swarmly.state.records import clean_reason
                ref = str(row.get("ref") or "").strip()
                phase = str(row.get("phase") or "").strip().lower()
                reason = str(row.get("reason") or "").strip()
                if not ref or any(ch.isspace() for ch in ref) \
                        or phase not in PHASES or target < 0:
                    malformed.append((f"PHASE: {ref} {phase}",
                                      "malformed PHASE target" if target < 0 else
                                      f"unknown phase {phase!r}" if ref else "malformed PHASE"))
                    continue
                if reason and phase not in ("blocked", "design"):
                    malformed.append((f"PHASE: {ref} {phase}",
                                      f"malformed PHASE: {phase!r} takes no reason"))
                    continue
                lines.append(PhaseLine(ref, phase, clean_reason(reason) if reason else "",
                                       target))
            elif kind == "unlink":
                ref = str(row.get("ref") or "").strip()
                if not ref or any(ch.isspace() for ch in ref) or target < 0:
                    malformed.append((f"UNLINK: {ref}",
                                      "malformed UNLINK target" if target < 0 else
                                      "malformed UNLINK"))
                    continue
                lines.append(UnlinkLine(ref, target))
            elif kind == "subject":
                text = clean_subject(row.get("text"))
                if not text or len(text) > SUBJECT_CAP:
                    malformed.append((f"SUBJECT: {row.get('text')!r}", "malformed SUBJECT"))
                    continue
                lines.append(SubjectLine(text))
        return lines, malformed

    async def _write_request(self, chat_id: int, thread_id: int, lines: list,
                             handles: list, by: str,
                             malformed: List[Tuple[str, str]]) -> None:
        """Write a coordinator's request under our own key for the lease holder to apply."""
        import secrets
        store = self.store
        if store is None or not store.ready:
            return
        from swarmly.state.records import now_iso
        alias = self.channel.config.identity.alias
        rid = secrets.token_hex(6)
        key = K.request(alias, rid)
        actor = str(by or K.norm(alias)).strip() or K.norm(alias)
        payload = {
            "id": rid,
            "at": now_iso(self.clock),
            "chat": int(chat_id),
            "topic": int(thread_id),
            "requester": K.norm(alias),
            "by": actor,
            "lines": self._encode_request_lines(lines),
            "handles": [str(handle) for handle in handles or ()],
            "refused": [[str(line), str(reason)] for line, reason in malformed or ()],
            # #1083: the requesting coordinator's gate state travels with its request;
            # the lease holder must not gate a non-Claude coordinator or skip a Claude one.
            "design_gate": self._design_gate_context(),
        }
        try:
            await store.refresh()
            # Opportunistically drop any of our older requests the holder already acked.
            await self.cleanup_own_requests()
            result = await store.write(key, payload)
            if not result.applied:
                logger.warning("registry: request %s was not accepted: %s",
                               key, getattr(result, "reason", ""))
        except Exception:                          # noqa: BLE001 - shadow: never fatal
            logger.warning("registry: could not write request %s", key, exc_info=True)

    def _is_home_entry(self, chat_id: int, thread_id: Optional[int]) -> bool:
        checker = getattr(self.channel, "_is_home_topic", None)
        if not callable(checker) or thread_id is None:
            return False
        try:
            return bool(checker(int(chat_id), int(thread_id)))
        except Exception:                              # noqa: BLE001 - unknown is not home
            return False

    async def _apply_topic_lines(self, chat_id: int, thread_id: Optional[int],
                                 lines: list, handles: list, by: str,
                                 malformed: Optional[List[Tuple[str, str]]] = None, *,
                                 wake: bool = True,
                                 out: Optional[Dict[str, Any]] = None,
                                 defer_report: bool = False,
                                 reply_text: str = "",
                                 design_gate: Any = _OWN_DESIGN_GATE) -> bool:
        """Apply registry lines to the topic a reply was written in (or its home targets).

        #1138: in a project's home topic, lines may name a work topic with ``in <topic id>``
        and untargeted assign/unassign/phase/unlink lines follow the item's work topic.
        """
        store = self.store
        if store is None or not store.ready or thread_id is None:
            return False
        malformed = list(malformed or [])
        if design_gate is _OWN_DESIGN_GATE:
            design_gate = self._design_gate_context()
        if lines:
            home_entry = self._is_home_entry(chat_id, thread_id)
            foreign = any(
                int(getattr(line, "target", 0) or 0)
                and int(getattr(line, "target", 0)) != int(thread_id)
                for line in lines)
            if home_entry or foreign:
                return await self._dispatch_control_lines(
                    chat_id, int(thread_id), lines, handles, by, malformed,
                    wake=wake, out=out, defer_report=defer_report,
                    reply_text=reply_text, design_gate=design_gate)
        return await self._apply_lines_here(
            chat_id, int(thread_id), lines, handles, by, malformed,
            wake=wake, out=out, defer_report=defer_report, from_home=False,
            origin=(int(chat_id), thread_id), design_gate=design_gate)

    def _link_matches(self, link: Any, parsed: Any, token: str) -> bool:
        """Whether a stored link record points at the parsed ref (or title token)."""
        if not isinstance(link, dict):
            return False
        provider = str(link.get("provider") or "")
        ref = str(link.get("ref") or "")
        title = str(link.get("title") or "").strip()
        if parsed is not None:
            if provider == parsed.provider and ref == parsed.ref:
                return True
            if provider == parsed.provider and parsed.title and title == parsed.title:
                return True
            if provider == "github" and parsed.provider == "github":
                from swarmly.state.approvals import parse_github_item
                one = parse_github_item(ref)
                other = parse_github_item(parsed.ref)
                if one is not None and other is not None \
                        and (one[0].lower(), int(one[1])) == (other[0].lower(), int(other[1])):
                    return True
            return False
        return bool(title and title == token)

    def _home_control_owners(self, ref: str, home_thread: int, project: Any,
                             ) -> List[int]:
        """Open work topics of *project* whose links match *ref* (home, #1138)."""
        from swarmly.state.links import parse_ref
        store = self.store
        if store is None:
            return []
        repo = str(getattr(project, "repo", "") or "")
        if not repo:
            try:
                repo = self._topic_project_repo(
                    int(self.channel.config.identity.home_channel_id or 0), home_thread)
            except Exception:                          # noqa: BLE001
                repo = ""
        parsed = parse_ref(ref, repo=repo or None)
        if parsed is None:
            return []
        work: List[int] = []
        other: List[int] = []
        for tid, data in self._topic_records():
            tid = int(tid)
            if tid == int(home_thread):
                continue
            if self._work_topic_problem(
                    int(self.channel.config.identity.home_channel_id or 0),
                    home_thread, tid, project):
                continue
            for raw in data.get("links") or ():
                if not isinstance(raw, dict):
                    continue
                role = str(raw.get("role") or "")
                if not self._link_matches(raw, parsed, str(ref).strip()):
                    continue
                if role == "work":
                    if tid not in work:
                        work.append(tid)
                elif tid not in other:
                    other.append(tid)
        return work if work else other

    def _tracking_owners(self, ref: str, project: Any, *,
                         exclude_thread_id: int = 0) -> List[int]:
        from swarmly.state.links import parse_ref
        store = self.store
        if store is None:
            return []
        repo = str(getattr(project, "repo", "") or "")
        parsed = parse_ref(ref, repo=repo or None)
        if parsed is None:
            return []
        home = int(self.channel.config.identity.home_channel_id or 0)
        owner = getattr(self.channel, "_project_owning_topic", None)
        owners: List[int] = []
        for tid, data in self._topic_records():
            tid = int(tid)
            if tid == int(exclude_thread_id) or tid in (self._gone | self._closed):
                continue
            if data.get("status") == "closed" or data.get("archived"):
                continue
            if callable(owner) and project is not None:
                try:
                    other = owner(home, tid, include_disabled=True)
                except Exception:                  # noqa: BLE001
                    other = None
                if other is None or getattr(other, "key", None) != getattr(project, "key", None):
                    continue
            for raw in data.get("links") or ():
                if not isinstance(raw, dict) or raw.get("role") != "tracking":
                    continue
                if self._link_matches(raw, parsed, str(ref).strip()):
                    if tid not in owners:
                        owners.append(tid)
        return owners

    def _project_for_work_topic(self, chat_id: int, thread_id: int) -> Optional[Any]:
        owner = getattr(self.channel, "_project_owning_topic", None)
        if callable(owner):
            try:
                found = owner(int(chat_id), int(thread_id), include_disabled=True)
                if found is not None:
                    return found
            except Exception:                      # noqa: BLE001
                pass
        router = getattr(self.channel, "router", None)
        if router is not None:
            try:
                return router.project_for(int(chat_id), int(thread_id), include_disabled=True)
            except Exception:                      # noqa: BLE001
                return None
        return None

    async def _relink_home_lines(self, chat_id: int, ops: Any, thread_id: int,
                                 topic: Any, lines: list, *, by: str, store: Any,
                                 name: str) -> Tuple[Any, Dict[int, str], List[Tuple[int, int, str]]]:
        """Move work/tracking links a home ``LINK: ... in <topic id>`` names (#1138)."""
        from swarmly.state.links import LinkLine, parse_ref
        refusals: Dict[int, str] = {}
        notices: List[Tuple[int, int, str]] = []
        project = self._project_for_work_topic(chat_id, thread_id)
        for idx, line in enumerate(lines):
            if not isinstance(line, LinkLine):
                continue
            role = str(line.role or "").lower()
            if role not in ("work", "tracking"):
                continue
            repo = ops.repo_for(topic) or self.registry._repo(thread_id) or ""
            parsed = parse_ref(line.ref, repo=repo or None)
            if parsed is None or parsed.provider != "github":
                continue
            try:
                ops._require_parsed_approval(parsed)
            except ValueError:
                continue                    # ops.apply refuses with the approval reason
            if role == "work":
                owner_tid = self._open_work_topic(
                    parsed.ref, exclude_thread_id=int(thread_id))
                if owner_tid is None:
                    continue
                ok, msg, info = await self.move_work_item(
                    int(owner_tid), int(thread_id), parsed.ref, by=by, _locked=True)
            else:
                owners = self._tracking_owners(parsed.ref, project,
                                               exclude_thread_id=int(thread_id))
                if len(owners) > 1:
                    listed = ", ".join(str(tid) for tid in owners)
                    refusals[idx] = (f"{parsed.title or parsed.ref} is tracking in more "
                                     f"than one topic ({listed}); UNLINK the others first")
                    continue
                if not owners:
                    continue
                owner_tid = owners[0]
                ok, msg, info = await self._move_tracking_item(
                    int(owner_tid), int(thread_id), parsed.ref, by=by, _locked=True)
            if not ok:
                refusals[idx] = msg or "could not move the item"
                continue
            label = str((info or {}).get("title") or parsed.title or line.ref)
            notices.append((int(owner_tid), int(thread_id), label))
            await store.refresh()
            topic = ops.topic(int(thread_id), name)
        return topic, refusals, notices

    async def _move_tracking_item(self, source_thread_id: int, target_thread_id: int,
                                  ref: str, *, by: str = "admin",
                                  _locked: bool = False) -> Tuple[bool, str, Dict[str, Any]]:
        """Atomically move a tracking link from *source* to *target* (#1138)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False, "Store is not ready or this bot does not hold the lease.", {}
        if int(source_thread_id) == int(target_thread_id):
            return False, "Source and target topic are the same.", {}
        home = int(self.channel.config.identity.home_channel_id or 0)
        checker = getattr(self.channel, "_is_home_topic", None)
        if callable(checker):
            try:
                if checker(home, int(target_thread_id)):
                    return (False, "Target topic is the home topic; work cannot be moved "
                                   "there.", {})
            except Exception:                      # noqa: BLE001 - unknown is not home
                pass
        src_proj = self._project_for_work_topic(home, int(source_thread_id))
        tgt_proj = self._project_for_work_topic(home, int(target_thread_id))
        if src_proj is not None and tgt_proj is not None \
                and getattr(src_proj, "key", None) != getattr(tgt_proj, "key", None):
            return (False, f"Cannot move between different projects "
                           f"({src_proj.key} vs {tgt_proj.key}).", {})
        from swarmly.state.records import (Assignment, Change, Link, RecordError, Topic,
                                           now_iso)
        target_key = self._github_item_key(ref)
        target_norm = str(ref or "").strip()

        def _matches(link_ref: str) -> bool:
            if target_key is not None:
                return self._github_item_key(link_ref) == target_key
            return str(link_ref or "").strip() == target_norm

        async with (contextlib.nullcontext() if _locked else self.topic_lock):
            await store.refresh()
            if int(target_thread_id) in (self._gone | self._closed):
                return False, "Target topic is closed or gone.", {}
            src_raw = store.read(K.topic(int(source_thread_id)))
            if not isinstance(src_raw, dict):
                return False, "Facts changed: source topic record no longer exists.", {}
            if src_raw.get("archived"):
                return False, "Source topic is archived; restore it first.", {}
            tgt_raw = store.read(K.topic(int(target_thread_id)))
            if isinstance(tgt_raw, dict) and (tgt_raw.get("status") == "closed"
                                              or tgt_raw.get("archived")):
                return False, "Target topic is closed.", {}
            try:
                src_topic = Topic.from_dict(src_raw)
                tgt_name = ((self.channel.topics.name(home, int(target_thread_id))
                             if getattr(self.channel, "topics", None) and home else "")
                            or f"Topic {target_thread_id}")
                stamp = now_iso(self.clock)
                tgt_topic = (Topic.from_dict(tgt_raw) if isinstance(tgt_raw, dict)
                             else Topic(topic_id=int(target_thread_id), chat_id=home,
                                        title=tgt_name, status="open", opened_by=by,
                                        opened_at=stamp))
            except RecordError as exc:
                return False, f"Invalid topic record: {exc}", {}
            src_link = next((item for item in src_topic.links
                             if item.role == "tracking" and _matches(item.ref)), None)
            if src_link is None:
                return False, "Facts changed: item is no longer tracking in the source topic.", {}
            moved_title = str(src_link.title or src_link.ref)
            moved_reason = str(getattr(src_link, "reason", "") or "")
            reviewed = [Assignment(
                agent=a.agent, role=a.role, assigned_by=a.assigned_by,
                assigned_at=a.assigned_at, effort=getattr(a, "effort", ""),
                effort_note=getattr(a, "effort_note", ""))
                for a in src_link.reviewers]
            existing = next((item for item in tgt_topic.links
                             if _matches(item.ref)), None)
            if existing is not None:
                if existing.role == "work":
                    return False, "Target topic already holds this item as work.", {}
                existing.role = "tracking"
                existing.status = existing.phase = existing.phase_at = None
                existing.blocked_on = None
                existing.assignees = []
                existing.depends_on = []
                existing.deps_error = ""
                existing.placement = ""
                if moved_title:
                    existing.title = moved_title
                if moved_reason:
                    existing.reason = moved_reason
                existing.reviewers = reviewed
                existing.updated_by, existing.updated_at = by, stamp
            else:
                new_link = Link(
                    id=tgt_topic.next_link_id(), provider=src_link.provider,
                    kind=src_link.kind, ref=src_link.ref, role="tracking",
                    title=moved_title, reason=moved_reason, reviewers=reviewed,
                    added_by=by, added_at=stamp, updated_by=by, updated_at=stamp)
                new_link.validate()
                tgt_topic.links.append(new_link)
            src_topic.history.append(Change(
                at=stamp, field="status", old="tracking", to="reference", by=by,
                link=src_link.id))
            src_link.role = "reference"
            src_link.status = src_link.phase = src_link.phase_at = None
            src_link.blocked_on = None
            src_link.assignees = []
            src_link.reviewers = []
            src_link.depends_on = []
            src_link.deps_error = ""
            src_link.placement = ""
            src_link.reason = ""
            src_link.updated_by, src_link.updated_at = by, stamp
            src_out = Topic.from_dict(src_topic.to_dict()).to_dict()
            tgt_out = Topic.from_dict(tgt_topic.to_dict()).to_dict()
            src_k = K.topic(int(source_thread_id))
            tgt_k = K.topic(int(target_thread_id))
            write_many = getattr(store, "write_many", None)
            try:
                if callable(write_many):
                    results = await write_many([(src_k, src_out), (tgt_k, tgt_out)])
                    if len(results) != 2 or not all(
                            getattr(r, "applied", False) for r in results):
                        if len(results) == 2:
                            if getattr(results[0], "applied", False) \
                                    and not getattr(results[1], "applied", False):
                                await store.write(src_k, src_raw)
                            elif getattr(results[1], "applied", False) \
                                    and not getattr(results[0], "applied", False):
                                await store.write(tgt_k, tgt_raw)
                        return False, "Save failed; neither topic was changed.", {}
                else:
                    r1 = await store.write(src_k, src_out)
                    if not getattr(r1, "applied", True):
                        return False, "Save failed; neither topic was changed.", {}
                    r2 = await store.write(tgt_k, tgt_out)
                    if not getattr(r2, "applied", True):
                        await store.write(src_k, src_raw)
                        return False, "Save failed; neither topic was changed.", {}
            except Exception as exc:               # noqa: BLE001
                return False, f"Save failed ({exc}); neither topic was changed.", {}
            owed_fn = getattr(self.channel, "owed_move_item", None)
            if callable(owed_fn):
                try:
                    owed_fn([src_link.ref], int(source_thread_id), int(target_thread_id))
                except Exception:                  # noqa: BLE001 - the move stands
                    logger.warning("owed: could not move rows for %s", src_link.ref,
                                   exc_info=True)
            return True, "moved", {"title": moved_title, "moved_refs": [src_link.ref]}

    def _work_topic_problem(self, chat_id: int, home_thread: int, tid: int,
                            project: Any) -> str:
        """Why *tid* is not a work topic the home coordinator may control ('' when it may)."""
        if project is None:
            return "the home topic has no project, so it cannot target a work topic"
        try:
            tid = int(tid)
        except (TypeError, ValueError):
            return f"topic {tid!r} is not a work topic of this project"
        if tid <= 0:
            return f"topic {tid!r} is not a work topic of this project"
        if tid == int(home_thread):
            return "the home topic cannot take work; name a work topic with `in <topic id>`"
        checker = getattr(self.channel, "_is_home_topic", None)
        if callable(checker):
            try:
                if checker(int(chat_id), tid):
                    return ("the home topic cannot take work; name a work topic with "
                            "`in <topic id>`")
            except Exception:                          # noqa: BLE001 - unknown is not home
                pass
        if tid in (self._gone | self._closed):
            return f"topic {tid} is closed or gone, not a work topic of this project"
        owner = getattr(self.channel, "_project_owning_topic", None)
        owning = None
        if callable(owner):
            try:
                owning = owner(int(chat_id), tid, include_disabled=True)
            except Exception:                          # noqa: BLE001
                owning = None
        if owning is None or (project is not None
                              and getattr(owning, "key", None) != getattr(project, "key", None)):
            return f"topic {tid} is not a work topic of this project"
        try:
            raw = self.store.read(K.topic(int(tid))) if self.store is not None else None
        except Exception:                              # noqa: BLE001
            raw = None
        if isinstance(raw, dict):
            status = str(raw.get("status") or "open").strip().lower()
            if status != "open" or raw.get("archived"):
                return f"topic {tid} is closed or archived, not a work topic of this project"
        return ""

    def _resolve_home_line(self, chat_id: int, home_thread: int, line: Any,
                           project: Any) -> Tuple[str, Optional[int], str]:
        """Where one line written in home applies: local, remote topic, or a refusal."""
        from swarmly.state.links import LinkLine, UnlinkLine
        target = int(getattr(line, "target", 0) or 0)
        if target:
            if target == int(home_thread):
                return "local", None, ""
            why = self._work_topic_problem(chat_id, home_thread, target, project)
            if why:
                return "refused", None, why
            return "remote", target, ""
        if isinstance(line, LinkLine):
            if str(line.role).lower() == "work":
                return ("refused", None,
                        "work cannot be linked in the home topic; name the work topic "
                        "with `in <topic id>`")
            return "local", None, ""
        ref = str(getattr(line, "ref", "") or "").strip()
        if not ref:
            return "local", None, ""
        if re.fullmatch(r"L\d+", ref, re.I):
            return ("refused", None,
                    f"{ref} is a topic-local link id; name the topic with `in <topic id>`")
        owners = self._home_control_owners(ref, home_thread, project)
        if len(owners) == 1:
            return "remote", int(owners[0]), ""
        if len(owners) > 1:
            listed = ", ".join(str(tid) for tid in owners)
            return ("refused", None,
                    f"{ref} is linked in more than one topic ({listed}); name the topic "
                    "with `in <topic id>`")
        # No work topic links it: a home link can still be unlinked in place.
        if isinstance(line, UnlinkLine):
            return "local", None, ""
        return ("refused", None,
                f"{ref} is not linked to a work topic in this project; LINK it with "
                "`in <topic id>` first")

    def _home_topic_link(self, thread_id: int, ref: str) -> Any:
        """The link *ref* names in the topic record, or None (#1156)."""
        store = self.store
        if store is None:
            return None
        raw = store.read(K.topic(int(thread_id)))
        if not isinstance(raw, dict):
            return None
        from swarmly.state.records import RecordError, Topic
        try:
            topic = Topic.from_dict(raw)
        except RecordError:
            return None
        return self._ops(int(thread_id)).find(topic, str(ref or ""))

    def _home_needs_work_link(self, thread_id: int, ref: str) -> bool:
        """Whether *ref* is not linked at all in *thread_id* (#1156)."""
        return self._home_topic_link(int(thread_id), ref) is None

    def _home_order_item(self, thread_id: int, line: Any) -> Optional[Tuple[str, int]]:
        """The GitHub item named by an accepted home line in *thread_id* (#1156)."""
        link = self._home_topic_link(
            int(thread_id), str(getattr(line, "ref", "") or ""))
        if link is None:
            return None
        from swarmly.state.approvals import parse_github_item
        item = parse_github_item(link.ref)
        return (item[0].lower(), int(item[1])) if item else None

    async def _dispatch_control_lines(self, chat_id: int, thread_id: int, lines: list,
                                      handles: list, by: str,
                                      malformed: List[Tuple[str, str]], *,
                                      wake: bool = True,
                                      out: Optional[Dict[str, Any]] = None,
                                      defer_report: bool = False,
                                      reply_text: str = "",
                                      design_gate: Any = None) -> bool:
        """Apply lines that name (or follow) another topic, keeping their order (#1138)."""
        from swarmly.state.links import AssignLine, LinkLine, PhaseLine, describe_line
        store = self.store
        if store is None or not store.ready:
            return False
        home_entry = self._is_home_entry(chat_id, thread_id)
        project = None
        if home_entry:
            owner = getattr(self.channel, "_project_owning_topic", None)
            if callable(owner):
                try:
                    project = owner(int(chat_id), int(thread_id))
                except Exception:                  # noqa: BLE001
                    project = None
        final_lines: List[Any] = []
        final_done: List[Any] = []
        all_refusals: List[Tuple[str, str]] = []
        ok_all = True
        pending_handles = list(handles or ())
        remote_orders: Dict[int, List[Tuple[Any, Any]]] = {}
        for line in lines:
            target = int(getattr(line, "target", 0) or 0)
            if home_entry:
                mode, tid, why = self._resolve_home_line(
                    chat_id, thread_id, line, project)
            elif target and target != int(thread_id):
                mode, tid, why = ("refused", None,
                                  "only the home coordinator can change another topic; "
                                  "write the line in the topic where the item lives")
            else:
                mode, tid, why = "local", None, ""
            if mode == "refused":
                final_lines.append(line)
                final_done.append("refused: " + why)
                all_refusals.append((describe_line(line), why))
                continue
            target_tid = int(tid) if mode == "remote" else int(thread_id)
            use_handles = pending_handles if mode == "local" else []
            if use_handles:
                pending_handles = []
            batch = [line]
            if mode == "remote" and isinstance(line, (AssignLine, PhaseLine)) \
                    and self._home_needs_work_link(target_tid, line.ref):
                # #1156: a home assign/phase for an item not linked in the target work
                # topic links it there as work first (moving an existing work link in the
                # one-step move).
                batch.insert(0, LinkLine(line.ref, "work", "", int(target_tid)))
            sub_out: Dict[str, Any] = {}
            try:
                ok = await self._apply_lines_here(
                    int(chat_id), target_tid, batch, use_handles, by, [],
                    wake=False, out=sub_out, defer_report=True,
                    from_home=(mode == "remote"),
                    origin=(int(chat_id), int(thread_id)), design_gate=design_gate)
            except Exception:                      # noqa: BLE001 - never drop the reply
                logger.warning("registry: home-targeted lines failed", exc_info=True)
                ok = False
                sub_out = {"lines": batch,
                           "done": ["refused: could not apply the line"] * len(batch),
                           "refusals": [(describe_line(item), "could not apply the line")
                                        for item in batch]}
            ok_all = bool(ok and ok_all)
            sub_lines = list(sub_out.get("lines") or batch)
            sub_done = list(sub_out.get("done") or [])
            if len(sub_done) < len(sub_lines):
                sub_done += ["refused: not applied"] * (len(sub_lines) - len(sub_done))
            final_lines.extend(sub_lines)
            final_done.extend(sub_done[:len(sub_lines)])
            if mode == "remote":
                line_done = next((done for one, done in zip(sub_lines, sub_done)
                                  if one is line), "refused: not applied")
                if not (isinstance(line_done, str)
                        and line_done.startswith("refused:")):
                    remote_orders.setdefault(target_tid, []).append((line, line_done))
            for pair in sub_out.get("refusals") or ():
                if tuple(pair) not in all_refusals:
                    all_refusals.append(tuple(pair))
        if remote_orders:
            wake_order = getattr(self.channel, "_queue_home_order_wake", None)
            if callable(wake_order):
                for target_tid, accepted in remote_orders.items():
                    item = None
                    for line, _done in accepted:
                        if isinstance(line, AssignLine):
                            item = self._home_order_item(target_tid, line)
                            if item is not None:
                                break
                    if item is None:
                        continue
                    brief = "\n".join(describe_line(line) for line, _done in accepted)
                    try:
                        await wake_order(
                            chat_id=int(chat_id), thread_id=int(target_tid),
                            repo=item[0], number=item[1], brief=brief,
                            source_chat=int(chat_id), source_thread=thread_id,
                            project=str(getattr(project, "key", "") or ""),
                            reply_text=reply_text)
                    except Exception:              # noqa: BLE001 - the line stands
                        logger.warning(
                            "registry: could not wake the coordinator for a home order",
                            exc_info=True)
        if pending_handles:
            extra: Dict[str, Any] = {}
            try:
                await self._apply_lines_here(
                    int(chat_id), int(thread_id), [], pending_handles, by, [],
                    wake=False, out=extra, defer_report=True, from_home=False,
                    origin=(int(chat_id), int(thread_id)), design_gate=design_gate)
            except Exception:                      # noqa: BLE001
                logger.warning("registry: could not link named peers", exc_info=True)
            for pair in extra.get("refusals") or ():
                if tuple(pair) not in all_refusals:
                    all_refusals.append(tuple(pair))
        for line, why in malformed:
            all_refusals.append((str(line), str(why)))
        if out is not None:
            out["lines"] = final_lines
            out["done"] = final_done
            out["refusals"] = all_refusals
            out["applied"] = bool(ok_all)
        if not defer_report and all_refusals:
            await self.report_refusals(chat_id, thread_id, all_refusals, wake=wake)
        return bool(ok_all)

    async def _apply_lines_here(self, chat_id: int, thread_id: Optional[int],
                                lines: list, handles: list, by: str,
                                malformed: Optional[List[Tuple[str, str]]] = None, *,
                                wake: bool = True,
                                out: Optional[Dict[str, Any]] = None,
                                defer_report: bool = False,
                                from_home: bool = False,
                                origin: Optional[Tuple[int, Optional[int]]] = None,
                                design_gate: Any = None) -> bool:
        """Apply LINK/ASSIGN/UNASSIGN/PHASE/UNLINK lines to one topic record."""
        store = self.store
        if store is None or not store.ready or thread_id is None:
            return False
        name = self.channel.topics.name(chat_id, thread_id) or ""
        notice_chat, notice_thread = origin if origin is not None else (chat_id, thread_id)
        done_items: List[str] = []
        refused_done_items: List[str] = []
        refusals: List[Tuple[str, str]] = list(malformed or [])
        effort_notes: List[str] = []
        move_cards: List[Tuple[int, str, str]] = []
        ok = True
        design_cache: Dict[str, Any] = {}
        if isinstance(design_gate, dict):
            try:
                design_cache = await self._prefetch_design_issues(
                    thread_id, lines, design_gate)
            except Exception:                      # noqa: BLE001 - unreadable fails closed
                logger.warning("design gate: prefetch failed", exc_info=True)
                design_cache = {}
        try:
            async with self.topic_lock:
                approval_reasons: Dict[Tuple[str, int], str] = {}
                await store.refresh()
                await self.ensure_legacy_approvals()
                base_ops = self._ops(thread_id)
                topic = base_ops.topic(thread_id, name)
                await self._ensure_inherited_approvals(
                    topic, lines, base_ops.repo_for(topic)
                    or self.registry._repo(thread_id) or "",
                    reasons=approval_reasons)
                ops = self._ops(thread_id, approval_reasons=approval_reasons)
                from swarmly.state.links import (AssignLine, LinkLine, SubjectLine,
                                                 describe_line)
                by_text = str(by or "").strip().lower()
                admin_source = by_text == "admin" or by_text.startswith("admin:")
                coordinators = ({K.norm(x) for x in
                                 self._topic_coordinator_aliases(chat_id, thread_id)}
                                if not admin_source else set())
                if any(isinstance(line, SubjectLine) for line in lines) and not admin_source \
                        and not from_home and K.norm(by) not in coordinators:
                    kept = []
                    for line in lines:
                        if isinstance(line, SubjectLine):
                            refusals.append((describe_line(line),
                                             "only the topic's coordinator or the admin "
                                             "changes its subject"))
                        else:
                            kept.append(line)
                    lines = kept
                # #1069: a LINK work for an item home has not placed here becomes a
                # request to home suggesting this topic; a developer ASSIGN differing from
                # an accepted plan is refused until the plan changes.
                redirect = getattr(self.channel, "_redirect_unplaced_link", None)
                if callable(redirect) and not from_home:
                    kept: list = []
                    for line in lines:
                        if isinstance(line, LinkLine) \
                                and str(line.role or "").lower() == "work":
                            try:
                                why = await redirect(chat_id, int(thread_id), line, by=by)
                            except Exception:      # noqa: BLE001 - fail closed on placement
                                logger.warning("registry: placement gate failed",
                                               exc_info=True)
                                why = ("not placed by home yet: the placement check "
                                       "failed; the item was not linked")
                            if why:
                                refusals.append((describe_line(line), why))
                                continue
                        kept.append(line)
                    lines = kept
                if not admin_source and not from_home:
                    plan_check = getattr(self.channel, "_plan_assign_refusal", None)
                    if callable(plan_check):
                        kept = []
                        for line in lines:
                            if isinstance(line, AssignLine) \
                                    and str(line.role or "").lower() == "developer":
                                try:
                                    why = plan_check(int(thread_id), line, topic)
                                except Exception:  # noqa: BLE001
                                    why = ""
                                if why:
                                    refusals.append((describe_line(line), why))
                                    continue
                            kept.append(line)
                        lines = kept
                # #1083 slice 3: while an item's phase is design, a Claude coordinator
                # with /claude_reviews on holds developer ASSIGN until the required
                # cross-check findings comment is on the issue. The gate context came from
                # the requesting coordinator (own reply or request payload), and GitHub
                # was read before this lock.
                if isinstance(design_gate, dict):
                    from swarmly.state.links import PhaseLine, parse_ref
                    from swarmly.state.records import now_iso
                    phase_over: Dict[str, str] = {}
                    phase_at_over: Dict[str, str] = {}
                    designer_over: Dict[str, str] = {}
                    repo_for = ops.repo_for(topic) \
                        or self.registry._repo(thread_id) or ""

                    def ref_key(token: Any) -> str:
                        token = str(token or "").strip().strip("<>")
                        parsed = parse_ref(token, repo=repo_for or None)
                        return parsed.ref if parsed is not None else token

                    for link in getattr(topic, "links", []) or []:
                        key = ref_key(link.ref)
                        phase_over[key] = str(link.phase or "").lower()
                        phase_at_over[key] = str(link.phase_at or "")
                        designer_over[key] = str(getattr(link, "designer", "") or "")
                    kept = []
                    for line in lines:
                        if isinstance(line, PhaseLine):
                            link = ops.find(topic, line.ref)
                            key = ref_key(link.ref if link is not None else line.ref)
                            phase = str(line.phase or "").lower()
                            if phase == "design":
                                if link is None \
                                        or str(link.phase or "").lower() != "design":
                                    phase_at_over[key] = now_iso(self.clock)
                                if str(getattr(line, "reason", "") or "").strip():
                                    try:
                                        designer_over[key] = ops._designer(line.reason)
                                    except Exception:  # noqa: BLE001 - apply refuses it
                                        designer_over[key] = ""
                            else:
                                designer_over[key] = ""
                            phase_over[key] = phase
                            kept.append(line)
                            continue
                        if isinstance(line, AssignLine) \
                                and str(line.role or "").lower() == "developer":
                            link = ops.find(topic, line.ref)
                            key = ref_key(link.ref if link is not None else line.ref)
                            phase = phase_over.get(key, "")
                            if phase == "design":
                                provider = link.provider if link is not None else ""
                                ref_text = link.ref if link is not None else key
                                if link is None:
                                    parsed = parse_ref(str(line.ref or ""),
                                                       repo=repo_for or None)
                                    if parsed is not None:
                                        provider = parsed.provider
                                        ref_text = parsed.ref
                                why = await self._design_assign_refusal(
                                    ref_text, provider,
                                    designer_over.get(key, ""),
                                    phase_at_over.get(key, ""),
                                    design_gate, design_cache)
                                if why:
                                    refusals.append((describe_line(line), why))
                                    continue
                        kept.append(line)
                    lines = kept
                relink_refusals: Dict[int, str] = {}
                moved_notices: List[Tuple[int, int, str]] = []
                if from_home:
                    topic, relink_refusals, moved_notices = await self._relink_home_lines(
                        chat_id, ops, int(thread_id), topic, lines, by=by, store=store,
                        name=name)
                apply_lines = [line for idx, line in enumerate(lines)
                               if idx not in relink_refusals]
                before_rows = [link.to_dict() for link in topic.links]
                start = len(topic.history)
                done_apply = ops.apply(topic, apply_lines, by)
                done = []
                cursor = 0
                for idx in range(len(lines)):
                    if idx in relink_refusals:
                        done.append("refused: " + relink_refusals[idx])
                    else:
                        done.append(done_apply[cursor])
                        cursor += 1
                root_repo = base_ops.repo_for(topic) or self.registry._repo(thread_id) or ""
                from swarmly.state import approvals as _approvals
                for line_i, said_i in zip(lines, done):
                    if not isinstance(line_i, LinkLine) \
                            or str(line_i.role or "").lower() not in ("work", "tracking") \
                            or str(said_i).startswith("refused"):
                        continue
                    if admin_source:
                        self._add_topic_roots(topic, [line_i.ref], root_repo)
                        continue
                    parsed_item = None
                    try:
                        from swarmly.state.links import parse_ref as _parse_ref
                        from swarmly.state.approvals import parse_github_item
                        _parsed = _parse_ref(line_i.ref, repo=root_repo or None)
                        parsed_item = (parse_github_item(_parsed.ref)
                                       if _parsed is not None
                                       and _parsed.provider == "github" else None)
                    except Exception:              # noqa: BLE001 - root is optional
                        parsed_item = None
                    if parsed_item is None:
                        continue
                    try:
                        rec = _approvals.approval_record(
                            self.store, parsed_item[0], int(parsed_item[1]))
                    except Exception:              # noqa: BLE001 - unreadable is not root
                        rec = None
                    if isinstance(rec, dict) and rec.get("approved") is True \
                            and str(rec.get("source") or "") != "inherited":
                        self._add_topic_roots(topic, [line_i.ref], root_repo)
                if out is not None:
                    out["lines"] = list(lines)
                    out["done"] = list(done[:len(lines)])
                refused_done_items = self._refused_phase_done_items(topic, lines, done)
                raw_refusals = self._line_refusals(lines, done)
                for line, said in zip(lines, done):
                    if (isinstance(said, str) and said.startswith("refused:")
                            and getattr(line, "role", None) == "work"
                            and getattr(line, "ref", None)):
                        m_owner = re.search(r"is tracked in topic (-?\d+)\b", said)
                        owner_tid = (int(m_owner.group(1)) if m_owner
                                     else self._open_work_topic(
                                         line.ref, exclude_thread_id=thread_id))
                        if owner_tid is not None:
                            move_cards.append((
                                int(owner_tid), str(line.ref),
                                str(getattr(line, "title", "") or "")))
                if move_cards:
                    from swarmly.github.monitor_text import safe_title
                    by_tid = {tid: (self._topic_title(chat_id, tid) or "another topic")
                              for tid, _, _ in move_cards}
                    for idx, (r_line, r_why) in enumerate(raw_refusals):
                        for tid, title_s in by_tid.items():
                            marker = f"is tracked in topic {tid}"
                            if marker in r_why:
                                r_why = r_why.replace(
                                    marker, f"is open work in «{safe_title(title_s)}»")
                        raw_refusals[idx] = (r_line, r_why)
                refusals += raw_refusals
                from swarmly.state.links import AssignLine as _AssignLine
                for line, said in zip(lines, done):
                    if not isinstance(line, _AssignLine) or not isinstance(said, str):
                        continue
                    if said.startswith("refused:") or " — " not in said:
                        continue
                    note = said.split(" — ", 1)[1].strip()
                    if "effort " in note.lower() and (
                            "lowered" in note.lower() or "ignored" in note.lower()):
                        effort_notes.append(
                            f"@{str(line.agent).lstrip('@')} on {line.ref}: {note}")
                if out is not None:
                    out["refusals"] = list(refusals)
                agents: List[str] = []
                if handles:
                    have: Set[str] = set()
                    for alias in topic.agents:
                        have |= self._handles_of(alias)
                    for handle in handles:
                        alias = self.agent_for_handle(handle)
                        if alias and K.norm(alias) not in have \
                                and self._bare(handle) not in have \
                                and alias not in agents:
                            agents.append(alias)
                done += [ops.link_agent(topic, alias, by) for alias in agents]
                if lines or agents:
                    saved = await ops.save(thread_id, topic)
                    if not saved:
                        ok = False
                        logger.info("registry: topic %s was not saved", thread_id)
                    else:
                        done_items = self._done_items(topic, start)
                        logger.info("registry: topic %s: %s",
                                    thread_id, "; ".join(done))
                        await self._carry_done_to_tracking(
                            thread_id, self._done_links(topic, start), by)
                        from swarmly.telegram import builds as builds_mod
                        await builds_mod.after_lines(self.channel, store, chat_id,
                                                     thread_id, lines, done, topic, by=by,
                                                     repo_default=root_repo,
                                                     before_rows=before_rows)
                        for source_tid, target_tid, label in moved_notices:
                            await self._post_move_notices(
                                chat_id, int(source_tid), int(target_tid), label)
                        from swarmly.telegram import handoff_holds as holds_mod
                        try:
                            await holds_mod.deliver_ready(self.channel, store)
                        except Exception:          # noqa: BLE001 - delivery retried on the beat
                            logger.warning("held hand-offs: delivery check failed",
                                           exc_info=True)
                elif malformed:
                    logger.warning("registry: topic %s reported malformed line(s)",
                                   thread_id)
        except Exception:                          # noqa: BLE001 - shadow: never fatal
            logger.warning("registry: the reply's lines were not recorded", exc_info=True)
            if out is not None:
                out["refusals"] = list(refusals)
                out["applied"] = False
            return False
        if not defer_report:
            await self.report_refusals(notice_chat, notice_thread, refusals, wake=wake)
        await self._report_effort_notes(notice_chat, notice_thread, effort_notes)
        post_move = getattr(self.channel, "_post_move_refusal_card", None)
        if callable(post_move) and not from_home:
            for owner_tid, ref_s, title_s in move_cards:
                try:
                    await post_move(chat_id, int(thread_id), owner_tid, ref_s, title_s)
                except Exception:                  # noqa: BLE001
                    logger.debug("registry: could not post move refusal card", exc_info=True)
        settled_items = done_items + [item for item in refused_done_items
                                      if item not in done_items]
        if ok:
            self._settle_owed_items(settled_items)
            settle_start = getattr(self.channel, "owed_settle_start_rows", None)
            if callable(settle_start):
                try:
                    settle_start()
                except Exception:              # noqa: BLE001 - the write stands
                    logger.warning("owed: could not settle start rows", exc_info=True)
        if ok and (done_items or refused_done_items):
            await self._prune_handover_notes()
        if out is not None:
            out["applied"] = bool(ok)
        return ok

    def _record_in_topic(self, chat_id: int, thread_id: Optional[int], lines: list,
                         handles: list, by: str,
                         refused: Optional[List[Tuple[str, str]]] = None, *,
                         reply_text: str = "") -> None:
        store = self.store
        malformed = list(refused or [])
        if store is None or not store.ready or thread_id is None \
                or not (lines or handles or malformed):
            return
        if int(chat_id) != int(self.channel.config.identity.home_channel_id or 0):
            return
        if handles and not lines and not malformed:
            data = store.read(K.topic(thread_id))
            have: Set[str] = set()
            for alias in (data or {}).get("agents") or {}:
                have |= self._handles_of(alias)
            fresh = False
            for handle in handles:
                alias = self.agent_for_handle(handle)
                if alias and K.norm(alias) not in have \
                        and self._bare(handle) not in have:
                    fresh = True
                    break
            if not fresh:
                return                                 # all linked already: no write
        if not store.holds_lease():
            if not self._may_coordinate_topic(chat_id, thread_id):
                return
            self._spawn(self._write_request(chat_id, int(thread_id), lines,
                                            list(handles or ()), by, malformed))
            return
        self._spawn(self._apply_topic_lines(chat_id, int(thread_id), lines,
                                            list(handles or ()), by, malformed,
                                            wake=True, reply_text=reply_text))

    def _topic_coordinator_aliases(self, chat_id: int, thread_id: Optional[int]) -> Set[str]:
        """Aliases that may coordinate this chat topic, as this lease holder sees them."""
        from types import SimpleNamespace
        out: Set[str] = set()

        def add(who: Any) -> None:
            if who is None:
                return
            text = str(who).strip().lstrip("@")
            if text:
                out.add(K.norm(text))

        channel = self.channel
        # #981: a project topic with its own copied roster admits only its roster
        # coordinator/stand-in; legacy project topics without a copied roster keep the
        # broader coordinator aliases below.
        router = getattr(channel, "router", None)
        project = None
        if router is not None and thread_id is not None:
            owning = getattr(channel, "_project_owning_topic", None)
            try:
                project = (owning(int(chat_id), thread_id) if callable(owning)
                           else router.project_for(int(chat_id), int(thread_id),
                                                  include_disabled=True))
            except Exception:                      # noqa: BLE001
                project = None
        if project is not None and thread_id is not None:
            resolver = getattr(channel, "_topic_roster_coordinator", None)
            assigned = ""
            if callable(resolver):
                try:
                    assigned = resolver(project, int(chat_id), thread_id) or ""
                except Exception:                  # noqa: BLE001
                    assigned = ""
            if assigned:
                try:
                    add(channel.routing_coordinator(int(chat_id), thread_id))
                except Exception:                  # noqa: BLE001
                    pass
                return out
        topic_coord = getattr(channel, "_topic_coordinator", None)
        if callable(topic_coord):
            try:
                add(topic_coord(SimpleNamespace(chat_id=int(chat_id),
                                                thread_id=thread_id)))
            except Exception:                      # noqa: BLE001 - try the next source
                pass
        route = getattr(channel, "routing_coordinator", None)
        if callable(route):
            try:
                add(route(int(chat_id), thread_id))
            except Exception:                      # noqa: BLE001
                pass
        store = self.store
        if store is not None and thread_id is not None:
            data = store.read(K.topic(int(thread_id))) or {}
            for alias, binding in (data.get("agents") or {}).items():
                if isinstance(binding, dict) \
                        and str(binding.get("role") or "").lower() == "coordinator":
                    add(alias)
        router = getattr(channel, "router", None)
        project = None
        if router is not None and thread_id is not None:
            try:
                project = router.project_for(int(chat_id), int(thread_id),
                                             include_disabled=True)
            except Exception:                      # noqa: BLE001
                project = None
        if project is not None:
            home = int(getattr(getattr(channel.config, "identity", None),
                               "home_channel_id", 0) or 0)
            members = None
            try:
                from swarmly.telegram.projects import project_members, topic_members_for
                members = topic_members_for(project, int(chat_id), int(thread_id),
                                            home_chat_id=home or None)
                if members is None:
                    members = project_members(project,
                                              getattr(project, "members", None))
            except Exception:                      # noqa: BLE001
                members = None
            canonical = getattr(channel, "_canonical_member_names", None)
            if isinstance(members, dict) and callable(canonical):
                try:
                    members = canonical(members)
                except Exception:              # noqa: BLE001
                    pass
            for alias, spec in (members or {}).items():
                roles = (spec.get("roles") if isinstance(spec, dict)
                         else getattr(spec, "roles", None)) or []
                if "coordinator" in [str(r).strip().lower() for r in roles]:
                    add(alias)
        else:
            # No project owns this topic: the swarm's named coordinator may act here.
            named = getattr(channel, "named_coordinator", None)
            if callable(named):
                try:
                    add(named())
                except Exception:              # noqa: BLE001
                    pass
        return out

    async def cleanup_own_requests(self) -> int:
        """Delete this bot's own request keys once the lease holder has acknowledged them."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or self.read_only:
            return 0
        alias = K.norm(self.channel.config.identity.alias)
        prefix = f"{K.REQUEST_PREFIX}{alias}/"
        own = [key for key in store.keys(prefix) if K.request_of(key) is not None]
        if not own:
            return 0
        raw_ack = store.read(K.REQUEST_ACKS)
        done = raw_ack.get("done") if isinstance(raw_ack, dict) else None
        if not isinstance(done, dict):
            return 0
        deleted = 0
        for key in own:
            if key not in done:
                continue
            try:
                result = await store.write(key, None)
            except Exception:                      # noqa: BLE001 - retried next beat
                logger.warning("registry: could not delete acknowledged request %s",
                               key, exc_info=True)
                continue
            if getattr(result, "applied", result):
                deleted += 1
        return deleted

    async def _write_request_acks(self, store: Any, done: Dict[str, Any]) -> bool:
        from swarmly.state.records import now_iso
        # Every applied key stays acknowledged until its owner deletes the request key;
        # process_requests then prunes the ack map to keys still present, so the store stays
        # bounded without ever evicting a live request (#985 review).
        try:
            result = await store.write(K.REQUEST_ACKS, {
                "done": dict(done), "at": now_iso(self.clock)})
            return bool(getattr(result, "applied", result))
        except Exception:                          # noqa: BLE001 - retried next beat
            logger.warning("registry: could not record applied requests", exc_info=True)
            return False

    async def process_requests(self) -> int:
        """The lease holder applies coordinator requests written by bots without the lease."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return 0
        applied = 0
        async with self._request_lock:
            await store.refresh()
            raw_ack = store.read(K.REQUEST_ACKS)
            done = ({str(k): v for k, v in (raw_ack.get("done") or {}).items()}
                    if isinstance(raw_ack, dict) else {})
            existing = {key for key in store.keys(K.REQUEST_PREFIX)
                        if K.request_of(key) is not None}
            # Requests deleted by their owner need no acknowledgement any more; keeping
            # the ack map bounded keeps request-acks inside one STATE line (#985 review).
            pruned = {key: at for key, at in done.items() if key in existing}
            if pruned != done:
                done = pruned
                await self._write_request_acks(store, done)
            rows: List[Tuple[str, str, Dict[str, Any]]] = []
            for key in sorted(existing):
                if key in done:
                    continue
                value = store.read(key)
                if isinstance(value, dict):
                    rows.append((str(value.get("at") or ""), key, value))
            rows.sort(key=lambda row: (row[0], row[1]))
            home = int(self.channel.config.identity.home_channel_id or 0)
            for at, key, value in rows:
                alias, _rid = K.request_of(key) or ("", "")
                try:
                    chat = int(value.get("chat") or 0)
                    topic = int(value.get("topic"))
                except (TypeError, ValueError):
                    chat, topic = 0, None
                if not alias or chat != home or topic is None:
                    logger.warning("registry: ignored invalid request %s", key)
                    done[key] = at
                    await self._write_request_acks(store, done)
                    continue
                coordinators = self._topic_coordinator_aliases(chat, topic)
                if alias not in coordinators:
                    logger.warning("registry: ignored request %s from non-coordinator %s",
                                   key, alias)
                    done[key] = at
                    await self._write_request_acks(store, done)
                    continue
                lines, malformed = self._decode_request_lines(value)
                actor = str(value.get("by") or alias).strip()
                from swarmly.state.links import SubjectLine
                only_subject = bool(lines) and all(isinstance(l, SubjectLine) for l in lines)
                actor_low = actor.lower()
                actor_admin = actor_low == "admin" or actor_low.startswith("admin:")
                if not actor or len(actor) > 64 or any(ch.isspace() for ch in actor) \
                        or (actor_admin and not only_subject):
                    actor = alias
                handles = [str(h) for h in value.get("handles") or () if str(h)]
                ok = await self._apply_topic_lines(
                    chat, topic, lines, handles, actor, malformed, wake=False,
                    design_gate=value.get("design_gate"))
                if not ok:
                    continue
                done[key] = at
                if await self._write_request_acks(store, done):
                    applied += 1
        return applied

    #: One refusal notice per topic and refused line(s), and one sender wake per topic, in
    #: this many clock seconds: a sender that repeats the same bad line is logged every time
    #: but not woken in a loop (#719, #732 review).
    REFUSAL_REPEAT_SECONDS = 600.0

    @staticmethod
    def _line_refusals(lines: list, done: list) -> List[Tuple[str, str]]:
        """The ``(line, reason)`` pairs for the lines ``RegistryOps.apply`` refused."""
        from swarmly.state.links import describe_line
        out: List[Tuple[str, str]] = []
        for line, said in zip(lines, done):
            if isinstance(said, str) and said.startswith("refused:"):
                out.append((describe_line(line), said[len("refused:"):].strip()))
        return out

    async def report_refusals(self, chat_id: int, thread_id: Optional[int],
                              refusals: List[Tuple[str, str]], *,
                              wake: bool = True,
                              held: Optional[List[Dict[str, Any]]] = None) -> None:
        """Log every refused control line and report it back visibly (#719).

        Every refusal in one turn that shares a cause (and any held hand-offs with the same
        cause, #1120) is reported as one line naming the cause and the fix -- the Approve
        button when the item is not approved. The notice goes into the topic (visible to
        the admin and peers) and, once per repeat window, into the sender's own token space
        as a transport notice so the bot that emitted the line re-plans instead of assuming
        it was recorded. The sender wake is throttled once per topic per window (a corrected
        line that is still wrong in a new way gets a notice but no new model turn). *wake*
        is false for the admin's own ``/topic`` pin and for held-only reports. A channel
        double with neither hook still gets the log lines; reporting never fails the record."""
        if not refusals and not held:
            return
        for line, reason in refusals:
            logger.warning("registry: refused control line in topic %s: %s — %s",
                           thread_id, line, reason)
        from swarmly.telegram import refusal_notice
        held_rows = refusal_notice.held_summary(held or ())
        notice = refusal_notice.format_notice(refusals, held_rows)
        now = float(self.clock())
        told = self.__dict__.setdefault("_refusal_told", {})
        woke = self.__dict__.setdefault("_refusal_wake_told", {})
        for table in (told, woke):
            for stale in [key for key, at in table.items()
                          if now - float(at or 0) >= self.REFUSAL_REPEAT_SECONDS]:
                table.pop(stale, None)
        key = (int(chat_id), thread_id, tuple(refusals),
               tuple((row.get("handle"), row.get("label"), row.get("reason"))
                     for row in held_rows))
        send_notice = key not in told
        if send_notice:
            told[key] = now
        topic_key = (int(chat_id), thread_id)
        wake_sender = wake and topic_key not in woke
        if wake_sender:
            woke[topic_key] = now
        send = getattr(self.channel, "send", None)
        if send_notice and callable(send):
            try:
                await send(notice, chat_id=chat_id, thread_id=thread_id, silent=True,
                           notice=True, allow_when_frozen=True, address_peers=False)
            except Exception:                          # noqa: BLE001 - shadow: never fatal
                logger.warning("registry: could not post the refusal notice", exc_info=True)
        own = getattr(self.channel, "_run_own_task", None)
        if wake_sender and callable(own):
            topics = getattr(self.channel, "topics", None)
            name = (topics.name(chat_id, thread_id)
                    if callable(getattr(topics, "name", None)) else None)
            brief = ("[Transport notice] The transport refused your registry control line(s) "
                     "in this topic: " + notice.replace("⚠️ ", "").replace("\n", "; ")
                     + ". Those lines changed nothing; write them corrected in your next "
                     "reply (for example `LINK:` a ref before `ASSIGN:`/`PHASE:` on it).")
            try:
                own(brief, chat_id, thread_id, name)
            except Exception:                          # noqa: BLE001 - shadow: never fatal
                logger.warning("registry: could not wake the sender about the refusal",
                               exc_info=True)

    async def _report_effort_notes(self, chat_id: int, thread_id: Optional[int],
                                   notes: List[str]) -> None:
        """Tell the topic (and the sender once) when an assignment effort was lowered/ignored."""
        if not notes:
            return
        now = float(self.clock())
        told = self.__dict__.setdefault("_effort_notes_told", {})
        for stale in [key for key, at in told.items()
                      if now - float(at or 0) >= self.REFUSAL_REPEAT_SECONDS]:
            told.pop(stale, None)
        key = (int(chat_id), thread_id, tuple(notes))
        if key in told:
            return
        told[key] = now
        notice = "\n".join(f"⚠️ Assignment effort: {note}" for note in notes)
        send = getattr(self.channel, "send", None)
        if callable(send):
            try:
                await send(notice, chat_id=chat_id, thread_id=thread_id, silent=True,
                           notice=True, allow_when_frozen=True, address_peers=False)
            except Exception:                      # noqa: BLE001 - shadow: never fatal
                logger.warning("registry: could not post the effort note", exc_info=True)
    @staticmethod
    def _done_items(topic: Any, start: int) -> List[str]:
        """The items whose phase this change moved to ``done``, from the registry's history.

        Reading the history, not the lines, is what makes "authorized" and "applied" the same
        thing: ``_phase`` records a change only when the phase actually moved, so a repeated
        ``PHASE: #N done`` (already done) settles nothing and cannot close a newer row (#603).
        """
        found: List[str] = []
        for change in topic.history[start:]:
            if str(getattr(change, "field", "") or "") != "phase" \
                    or str(getattr(change, "to", "") or "") != "done":
                continue
            link = topic.link(str(getattr(change, "link", "") or ""))
            item = _item_of_link(link) if link is not None else ""
            if item and item not in found:
                found.append(item)
        return found

    async def _prune_handover_notes(self) -> None:
        """Remove stored handover notes whose issue just closed or reached done (#982)."""
        prune = getattr(self.channel, "_prune_handover_notes", None)
        if not callable(prune):
            return
        try:
            await prune()
        except Exception:                          # noqa: BLE001 - the registry write stands
            logger.warning("handover: pruning after phase done failed", exc_info=True)

    def _settle_owed_items(self, items: List[str]) -> None:
        """Close the owed rows of the items whose phase became done (#603, #1012).

        The registry write has landed; a settlement that fails is logged and never undoes it.
        A channel without the owed table (a shadow/test double) simply settles nothing.
        """
        settle = getattr(self.channel, "owed_settle_item_done", None)
        if not callable(settle):
            return
        seen: Set[str] = set()
        for item in items:
            if not item or item in seen:
                continue
            seen.add(item)
            try:
                closed = settle(item)
            except Exception:                      # noqa: BLE001 - the registry write stands
                logger.warning("owed: could not settle the rows for %s", item, exc_info=True)
                continue
            if closed:
                logger.info("owed: PHASE done on %s closed %d row(s)", item, len(closed))

    @staticmethod
    def _linkage_refusal(said: Any) -> bool:
        """Whether a PHASE refusal is only that its ref is not a linked work item (#1012).

        Matched against the registry ops' exact refusal shapes, never a substring: a link
        title is untrusted text and could contain those words inside an approval refusal.
        """
        text = str(said or "").strip().lower()
        if not text.startswith("refused:"):
            return False
        reason = text[len("refused:"):].strip()
        return bool(
            re.fullmatch(r"\S+ is not linked to this topic \(link: it first\)", reason)
            or re.fullmatch(
                r"l\d+ is a (?:reference|tracking) link, not a work item", reason))

    def _refused_phase_done_items(self, topic: Any, lines: list,
                                  done: list) -> List[str]:
        """Items named by ``PHASE: <ref> done`` lines refused only for not being linked (#1012).

        A PR named by owed rows is often not a linked work item, so the registry refuses the
        coordinator's line; the line is still a fact that ends those rows, and they settle
        without the registry recording a link the admin never made.
        """
        from swarmly.telegram.owed import item_of
        from swarmly.state.links import PhaseLine
        found: List[str] = []
        for line, said in zip(lines, done):
            if not isinstance(line, PhaseLine) \
                    or str(getattr(line, "phase", "") or "").lower() != "done":
                continue
            if not self._linkage_refusal(said):
                continue
            label = item_of(getattr(line, "ref", ""))
            if not label and topic is not None:
                token = str(getattr(line, "ref", "") or "").strip()
                link = None
                if token.upper().startswith("L") and hasattr(topic, "link"):
                    link = topic.link(token.upper())
                if link is not None:
                    label = item_of(getattr(link, "title", "")) \
                        or item_of(getattr(link, "ref", ""))
            if label and label not in found:
                found.append(label)
        return found

    def route_facts(self, chat_id: int, thread_id: Optional[int]) -> Optional[Any]:
        """The registry's facts for routing a message in this topic, or None when routing
        stays with the mention rules: the store is not ready, there is no coordinator (lease
        lapsed), the topic's record is closed, or it is Swarm pulse. A topic with no record
        yet routes as a new one: the coordinator is linked.

        Agents are named by alias *and* handle in ``linked``, so a peer's own spelling of an
        alias never decides a match (review)."""
        from swarmly.telegram.routing import Facts
        store = self.store
        if store is None or not store.ready:
            return None
        if thread_id is None or int(chat_id) != int(
                self.channel.config.identity.home_channel_id or 0):
            return None
        pulse = getattr(self.channel, "_pulse_topic", None)
        if callable(pulse) and pulse() == thread_id:
            return None                        # transport-only: nothing there is routed
        chooser = getattr(self.channel, "routing_coordinator", None)
        found = chooser(chat_id, thread_id) if callable(chooser) else None
        # §6.3: a project topic routes by its project's lease; General and unbound topics by
        # the swarm's (5.3c). A non-string answer (a stubbed channel) keeps the swarm holder.
        holder = str(found).strip() if isinstance(found, str) else store.holder()
        data = store.read(K.topic(thread_id))
        if not holder or (data and data.get("status") == "closed"):
            return None
        # A topic with no record yet is a new one, and the coordinator's (live, 25 Oct: the
        # admin's first message in a fresh topic reached nobody). The holder's beat writes
        # its record; until then only the coordinator is linked.
        data = data or {"agents": {holder: {}}}
        unlinked = self._unlinked_since_last_turn(data)
        linked: Set[str] = set()
        for alias in data.get("agents") or {}:
            linked |= self._handles_of(alias)
        holder_handle = self._bare((store.read(K.agent(holder, "profile")) or {}).get("handle"))
        identity = self.channel.config.identity
        is_home = False
        checker = getattr(self.channel, "_is_home_topic", None)
        if callable(checker):
            try:
                is_home = bool(checker(int(chat_id), thread_id))
            except Exception:                      # noqa: BLE001 - unknown is not home
                is_home = False
        return Facts(me=K.norm(identity.alias), coordinator=K.norm(holder),
                     linked=frozenset(linked), coordinator_handle=holder_handle or None,
                     me_handle=self._bare(identity.name) or None, home=is_home)

    @staticmethod
    def _unlinked_since_last_turn(data: dict) -> Set[str]:
        """Agents whose latest role change in the topic's history is an /unlink."""
        latest: Dict[str, Any] = {}
        for change in data.get("history") or []:
            if change.get("field") == "role" and change.get("agent"):
                latest[K.norm(change["agent"])] = change.get("to")
        return {alias for alias, to in latest.items() if to == "unlinked"}

    #: How often the lease holder asks GitHub where its linked items stand.
    GITHUB_EVERY_SECONDS = 900.0

    def _topic_records(self) -> list:
        """(topic id, record) for every topic in the store."""
        out = []
        store = self.store
        if store is None:
            return out
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is not None and place[1] is None:
                out.append((place[0], store.read(key) or {}))
        return out

    def _refs_topic(self, refs: list, repo: Optional[str], role: Optional[str], *,
                    want_closed: bool) -> Optional[tuple]:
        """The open topic whose explicit links name one of ``refs`` (``#12``) in ``repo``,
        among links that are closed (``want_closed``) or not. See :meth:`topic_for_refs`."""
        import re
        if self.store is None or not refs:
            return None
        repo = (repo or self.registry._repo() or "").lower()
        wanted = {str(ref).lstrip("#") for ref in refs}
        gone = self._gone | self._closed
        rank = {"work": 0, "tracking": 1, "reference": 2}
        best = None
        matched: Set[str] = set()
        for topic_id, data in self._topic_records():
            if data.get("status") == "closed" or int(topic_id) in gone:
                continue
            if data.get("archived") and not want_closed:
                continue
            for link in data.get("links") or []:
                if link.get("added_by") == "legacy" or link.get("provider") != "github":
                    continue
                if role is not None and link.get("role") != role:
                    continue
                found = re.match(r"https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)",
                                 str(link.get("ref") or ""))
                if not found or (repo and found.group(1).lower() != repo):
                    continue
                if found.group(2) not in wanted:
                    continue
                archived = bool(data.get("archived"))
                if archived and want_closed:
                    pass                             # any linked open issue brings it back
                else:
                    if (link.get("status") == "closed") != want_closed:
                        continue
                    if want_closed and link.get("role") != "work":
                        continue                     # only a work link can be reopened (#886)
                matched.add(found.group(1).lower())
                score = rank.get(link.get("role"), 3)
                recent = (str(link.get("added_at") or ""), int(topic_id))
                if best is None or score < best[0] or \
                        (score == best[0] and recent > best[1]):
                    best = (score, recent, topic_id)
        if best is None or len(matched) > 1:
            return None                                # none, or two repos' #N: no guess
        return int(self.channel.config.identity.home_channel_id or 0), int(best[2])

    def topic_for_refs(self, refs: list, repo: Optional[str] = None,
                       role: Optional[str] = None) -> Optional[tuple]:
        """The open topic whose explicit links name one of ``refs`` (``#12``) in ``repo``
        (default: the one repo this swarm's projects share; with several, a number is matched
        in any of them, and one that two repos' links both name routes nothing, #518); legacy
        guesses do not count. With *role* given, only a link of that role matches (#866: a
        closed tracking issue follows its ``tracking`` link). A work item first, then a
        tracking link, then a reference; within each, the link added most recently
        (the admin's ``/topic #N`` re-adds it), then the newer topic. Matched on the link's URL,
        not its title (a titled link keeps routing, and #40 in another repo is not this repo's
        #40). A topic deleted here, or found closed, is never the answer.

        #886: synchronous callers (chat refs, private hand-offs) cannot check GitHub, so
        this stays open-only. The watcher asks :meth:`closed_topic_for_refs` after verifying
        the item is still open on GitHub, and reopens the link."""
        return self.open_topic_for_refs(refs, repo, role)

    def open_topic_for_refs(self, refs: list, repo: Optional[str] = None,
                            role: Optional[str] = None) -> Optional[tuple]:
        """Only the topic whose *open* explicit link names one of ``refs`` (#886)."""
        return self._refs_topic(refs, repo, role, want_closed=False)

    def closed_topic_for_refs(self, refs: list, repo: Optional[str] = None,
                              role: Optional[str] = None) -> Optional[tuple]:
        """The open topic whose *closed work* link names one of ``refs`` (#886), or None.
        Callers check the item is still open on GitHub before routing there."""
        return self._refs_topic(refs, repo, role, want_closed=True)

    def topic_gone(self, thread_id: int, *, deleted: bool) -> None:
        """A topic was deleted or closed: this bot routes nothing to it. A deleted one
        (``deleted``) is gone for good, and the lease holder closes its record, so no bot's
        notice follows its links there. A closed one can be reopened: it is skipped until a
        message is seen there again (:meth:`topic_seen`), and its record and its items' GitHub
        check stay as they are."""
        thread_id = int(thread_id)
        if not deleted:
            self._closed.add(thread_id)
            return
        self._gone.add(thread_id)
        self._closed.discard(thread_id)
        store = self.store
        if store is None or not store.ready or not store.holds_lease():
            return
        if (store.read(K.topic(thread_id)) or {}).get("status") != "open":
            return

        async def record() -> None:
            from swarmly.state.records import Change, Topic, now_iso
            try:
                async with self.topic_lock:
                    await store.refresh()
                    current = store.read(K.topic(thread_id))
                    if not current or current.get("status") != "open":
                        return
                    topic = Topic.from_dict(current)
                    stamp = now_iso(self.clock)
                    topic.history.append(Change(at=stamp, field="status", old="open",
                                                to="closed", by="transport"))
                    topic.status, topic.closed_at = "closed", stamp
                    if await self._ops(thread_id).save(thread_id, topic):
                        logger.info("registry: topic %s is gone; its record is closed",
                                    thread_id)
            except Exception:                          # noqa: BLE001 - shadow: never fatal
                logger.warning("registry: a gone topic's record was not closed",
                               exc_info=True)
        self._spawn(record())

    def topic_seen(self, thread_id: int) -> None:
        """A message was seen in a topic: it is open again, if a post had found it closed."""
        self._closed.discard(int(thread_id))

    async def activate_link(self, thread_id: int, repo: str, number: int,
                            *, is_pr: bool = False) -> bool:
        """Reopen a closed work link whose GitHub item is still open (#886).

        New activity on ``repo#number`` still routes to the topic that linked it closed; the
        lease holder marks that link active again -- status ``open``, and a ``done`` phase back
        to ``review`` for a PR or ``development`` for an issue -- with its history recorded.
        """
        import re
        store = self.store
        if store is None or not getattr(store, "ready", False) or thread_id is None \
                or not store.holds_lease():
            return False
        repo_n = str(repo or "").strip().lower()
        if not repo_n or number is None:
            return False
        from swarmly.state.records import Change, RecordError, Topic, now_iso
        pattern = re.compile(r"https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)",
                             re.IGNORECASE)
        async with self.topic_lock:
            await store.refresh()
            current = store.read(K.topic(int(thread_id)))
            if not current or current.get("status") == "closed":
                return False
            try:
                topic = Topic.from_dict(current)
            except RecordError as exc:
                logger.warning("registry: cannot reopen a link in topic %s: %s", thread_id, exc)
                return False
            stamp = now_iso(self.clock)
            changed = False
            restored = bool(topic.archived)
            if restored:
                topic.archived = False
                topic.archived_at = None
                topic.archived_by = ""
                topic.archive_reason = ""
                topic.archive_pending = True
                topic.history.append(Change(at=stamp, field="archived", old=True, to=False,
                                            by="github"))
                changed = True
            for link in topic.links:
                if link.role != "work" or link.status != "closed":
                    continue
                found = pattern.match(str(link.ref or ""))
                if not found or found.group(1).lower() != repo_n \
                        or int(found.group(2)) != int(number):
                    continue
                new_phase = "review" if is_pr else "development"
                if link.phase == "done":
                    topic.history.append(Change(at=stamp, field="phase", old=link.phase,
                                                to=new_phase, by="github", link=link.id))
                    link.phase, link.phase_at = new_phase, stamp
                topic.history.append(Change(at=stamp, field="status", old=link.status,
                                            to="open", by="github", link=link.id))
                link.status = "open"
                link.updated_by, link.updated_at = "github", stamp
                changed = True
            if not changed:
                return False
            result = await store.write(K.topic(int(thread_id)),
                                       Topic.from_dict(topic.to_dict()).to_dict())
            applied = bool(result.applied)
        if not applied:
            return False
        logger.info("registry: topic %s link to %s#%s reopened (still open on GitHub)",
                    thread_id, repo, number)
        if restored:
            home = int(self.channel.config.identity.home_channel_id or 0)
            reopen_fn = getattr(self.channel, "_telegram_reopen_topic", None)
            reopened, error = True, ""
            if callable(reopen_fn) and home:
                try:
                    answer = await reopen_fn(home, int(thread_id))
                    if isinstance(answer, tuple):
                        reopened, error = bool(answer[0]), str(answer[1] or "")
                    else:
                        reopened = bool(answer)
                except Exception as exc:               # noqa: BLE001 - record is restored
                    reopened, error = False, str(exc)
            if reopened:
                try:
                    await self.channel._set_archive_pending(int(thread_id), False)
                except Exception:                      # noqa: BLE001 - pending retries
                    pass
            else:
                report = getattr(self.channel, "_report_archive_sync_problem", None)
                if callable(report):
                    try:
                        await report(int(thread_id), archived=False,
                                     error=error or "could not reopen the Telegram topic")
                    except Exception:                  # noqa: BLE001
                        pass
            mark = getattr(self.channel, "_mark_archive_cards_restored", None)
            if callable(mark):
                try:
                    await mark(int(thread_id))
                except Exception:                      # noqa: BLE001
                    pass
            self._closed.discard(int(thread_id))
            dead = getattr(self.channel, "_dead_topics", None)
            if isinstance(dead, set):
                dead.discard((home, int(thread_id)))
        return True

    async def record_close_decision(self, thread_id: Optional[int], repo: str,
                                    number: int, *, items: Any = (),
                                    by: str = "transport", closed_at: str = "",
                                    note: str = "") -> bool:
        """Record a tracking close decision in a linked topic's registry (#910 item 3).

        The linked topic's link(s) for ``repo#number`` are marked done (a work link's phase
        and status, or a ``phase -> done`` history change for a tracking/reference link),
        and each still-open or moved-away item in *items* becomes its own work link there
        (unless another topic already tracks it as work). Returns whether a write applied.
        """
        store = self.store
        if store is None or not getattr(store, "ready", False) or thread_id is None \
                or not store.holds_lease():
            return False
        repo_n = str(repo or "").strip().lower()
        if not repo_n or number is None:
            return False
        from swarmly.state.records import RecordError, Topic, now_iso
        async with self.topic_lock:
            await store.refresh()
            current = store.read(K.topic(int(thread_id)))
            if not current or current.get("status") == "closed" \
                    or current.get("archived"):
                return False
            try:
                topic = Topic.from_dict(current)
            except RecordError as exc:
                logger.warning("registry: cannot record %s#%s close in topic %s: %s",
                               repo_n, number, thread_id, exc)
                return False
            stamp = str(closed_at or "").strip() or now_iso(self.clock)
            changed = self._apply_close_decision(topic, repo_n, int(number), items,
                                                by=by, stamp=stamp)
            if not changed:
                return False
            try:
                payload = Topic.from_dict(topic.to_dict()).to_dict()
            except RecordError as exc:
                logger.warning("registry: invalid record for %s close: %s", repo_n, exc)
                return False
            try:
                result = await store.write(K.topic(int(thread_id)), payload)
            except Exception:                          # noqa: BLE001 - caller logs, poll lives
                logger.warning("registry: could not save %s#%s close in topic %s",
                               repo_n, number, thread_id, exc_info=True)
                return False
            applied = bool(getattr(result, "applied", result))
            if applied:
                logger.info("registry: topic %s records %s#%s closed (%s)",
                            thread_id, repo_n, number, note or by)
            return applied

    @staticmethod
    def _latest_phase_is_done(topic: Any, link_id: str) -> bool:
        """Whether the latest phase change on *link_id* is a non-GitHub ``done`` (#910)."""
        latest = None
        for change in topic.history:
            if change.field == "phase" and change.link == link_id:
                latest = change
        if latest is None or str(latest.to or "") != "done":
            return False
        return str(latest.by or "").strip().lower() not in ("", "github")

    def _apply_close_decision(self, topic: Any, repo: str, number: int, items: Any, *,
                              by: str, stamp: str) -> bool:
        from swarmly.state.records import Change
        changed = False
        for link in topic.links:
            found = _GITHUB_URL.match(str(link.ref or ""))
            if not found or found.group(1).lower() != repo \
                    or int(found.group(2)) != int(number):
                continue
            this_link = False
            if link.role == "work":
                if link.phase != "done":
                    topic.history.append(Change(at=stamp, field="phase", old=link.phase,
                                                to="done", by=by, link=link.id))
                    link.phase, link.phase_at = "done", stamp
                    this_link = True
                if link.status != "closed":
                    topic.history.append(Change(at=stamp, field="status", old=link.status,
                                                to="closed", by=by, link=link.id))
                    link.status = "closed"
                    this_link = True
                if this_link:
                    for assignment in link.assignees:
                        assignment.effort = ""
                        assignment.effort_note = ""
                    link.updated_by, link.updated_at = by, stamp
            else:
                if not self._latest_phase_is_done(topic, link.id):
                    topic.history.append(Change(at=stamp, field="phase", old=None,
                                                to="done", by=by, link=link.id))
                    this_link = True
            changed = this_link or changed
        return self._rehome_items(topic, repo, items, by=by, stamp=stamp) or changed

    def _rehome_items(self, topic: Any, repo: str, items: Any, *,
                      by: str, stamp: str) -> bool:
        """Add each approved numbered item as its own work link in *topic* (#910 item 3).

        Rehoming must not manufacture open work links for unapproved issues (#967): a link
        added here would otherwise pass the legacy open-work approval fallback.  An
        unapproved item is skipped until the admin approves it.
        """
        from swarmly.state.approvals import is_approved
        from swarmly.state.records import Link
        added = False
        for raw in items or ():
            text = str(raw or "").strip().lstrip("#")
            if not text or not text.split()[0].isdigit():
                continue
            item = int(text.split()[0])
            if not is_approved(self.store, repo, item):
                logger.info("registry: not rehoming unapproved %s#%s in topic %s",
                            repo, item, topic.topic_id)
                continue
            ref = f"https://github.com/{repo.lower()}/issues/{item}"
            if any(str(link.ref or "").lower() == ref.lower() for link in topic.links):
                continue
            if self._work_topic_elsewhere(topic.topic_id, ref):
                continue
            topic.links.append(Link(
                id=topic.next_link_id(), provider="github", kind="issue", ref=ref,
                role="work", title=f"#{item}", added_by=by, added_at=stamp,
                updated_by=by, updated_at=stamp, status="open", phase="development",
                phase_at=stamp))
            added = True
        return added

    def _work_topic_elsewhere(self, topic_id: int, ref: str) -> bool:
        """Whether another open topic already tracks *ref* as a work link."""
        want = str(ref or "").lower()
        for other_id, data in self._topic_records():
            if int(other_id) == int(topic_id) or data.get("status") == "closed" \
                    or int(other_id) in self._gone:
                continue
            for link in data.get("links") or []:
                if link.get("role") == "work" \
                        and str(link.get("ref") or "").lower() == want:
                    return True
        return False

    @staticmethod
    def _done_links(topic: Any, start: int) -> List[Tuple[Any, str]]:
        """The GitHub links whose phase this change moved to ``done`` (#910 item 3)."""
        out: List[Tuple[Any, str]] = []
        for change in topic.history[start:]:
            if str(getattr(change, "field", "") or "") != "phase" \
                    or str(getattr(change, "to", "") or "") != "done":
                continue
            if str(getattr(change, "by", "") or "").strip().lower() in ("", "github"):
                continue
            link = topic.link(str(getattr(change, "link", "") or ""))
            if link is not None and link.provider == "github":
                out.append((link, str(getattr(change, "at", "") or "")))
        return out

    async def _carry_done_to_tracking(self, source_topic_id: Any,
                                      done_links: List[Tuple[Any, str]],
                                      by: str) -> None:
        """Carry a done decision into other topics that link the issue as tracking (#910).

        The caller holds ``topic_lock`` and has already saved its own topic. Other topics'
        work links are left alone (they keep their own GitHub reconcile); only a tracking
        link gets the decision recorded, with the source topic not reopened or changed.
        """
        store = self.store
        if not done_links or store is None or not getattr(store, "ready", False) \
                or not store.holds_lease():
            return
        from swarmly.state.records import Change, RecordError, Topic
        for link, at in done_links:
            found = _GITHUB_URL.match(str(link.ref or ""))
            if not found:
                continue
            repo_n, number = found.group(1).lower(), int(found.group(2))
            stamp = at or ""
            for topic_id, data in self._topic_records():
                if int(topic_id) == int(source_topic_id) or data.get("status") == "closed" \
                        or int(topic_id) in self._gone:
                    continue
                try:
                    topic = Topic.from_dict(data)
                except RecordError:
                    continue
                changed = False
                for target in topic.links:
                    if target.role != "tracking":
                        continue
                    tf = _GITHUB_URL.match(str(target.ref or ""))
                    if not tf or tf.group(1).lower() != repo_n \
                            or int(tf.group(2)) != number:
                        continue
                    if self._latest_phase_is_done(topic, target.id):
                        continue
                    topic.history.append(Change(at=stamp, field="phase", old=None,
                                                to="done", by=by, link=target.id))
                    changed = True
                if not changed:
                    continue
                try:
                    result = await store.write(K.topic(int(topic_id)),
                                               Topic.from_dict(topic.to_dict()).to_dict())
                except Exception:                      # noqa: BLE001 - shadow: never fatal
                    logger.warning("registry: could not carry %s#%s done to topic %s",
                                   repo_n, number, topic_id, exc_info=True)
                    continue
                if getattr(result, "applied", False):
                    logger.info("registry: topic %s records %s#%s done (%s)",
                                topic_id, repo_n, number, by)

    @staticmethod
    def _github_item_key(ref: str) -> Optional[Tuple[str, int]]:
        import re
        match = re.match(
            r"https?://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)",
            str(ref or "").strip(), re.IGNORECASE)
        return (match.group(1).lower(), int(match.group(2))) if match else None

    @staticmethod
    def _add_topic_roots(topic: Any, refs: Any, default_repo: str = "") -> bool:
        """Record admin-approved root items on *topic* (#1132), de-duplicated."""
        from swarmly.state.approvals import parse_github_item
        from swarmly.state.links import parse_ref
        changed = False
        for ref in refs or ():
            raw = str(ref or "").strip()
            if not raw:
                continue
            parsed = parse_ref(raw, repo=default_repo or None)
            item = (parse_github_item(parsed.ref) if parsed is not None
                    and parsed.provider == "github" else parse_github_item(raw))
            if item is None:
                continue
            key = f"{str(item[0]).strip().lower()}#{int(item[1])}"
            if key not in topic.approved_roots:
                topic.approved_roots.append(key)
                changed = True
        return changed

    async def record_topic_root(self, thread_id: int, repo: str, number: int) -> bool:
        """Record ``repo#number`` as an admin-approved root on the topic (#1132)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) \
                or not store.holds_lease():
            return False
        try:
            tid = int(thread_id)
            num = int(number)
        except (TypeError, ValueError):
            return False
        if tid <= 0 or num <= 0 or not str(repo or "").strip():
            return False
        home = int(self.channel.config.identity.home_channel_id or 0)
        name = ""
        if getattr(self.channel, "topics", None) is not None and home:
            try:
                name = self.channel.topics.name(home, tid) or ""
            except Exception:                      # noqa: BLE001 - name is optional
                name = ""
        async with self.topic_lock:
            await store.refresh()
            ops = self._ops(tid)
            topic = ops.topic(tid, name)
            if not self._add_topic_roots(topic, [f"{repo}#{num}"], str(repo)):
                return True
            return await ops.save(tid, topic)

    def _open_work_topic(self, ref: str, *,
                         exclude_thread_id: Optional[int] = None) -> Optional[int]:
        """Topic id holding an open ``work`` link for *ref* in the same project, or None (#894)."""
        store = self.store
        if store is None:
            return None
        target_key = self._github_item_key(ref)
        target_norm = str(ref or "").strip()
        gone = self._gone | self._closed
        router = getattr(self.channel, "router", None)
        home = int(self.channel.config.identity.home_channel_id or 0)
        my_project = (router.project_for(home, int(exclude_thread_id), include_disabled=True)
                      if router is not None and exclude_thread_id is not None else None)
        for tid, data in self._topic_records():
            if exclude_thread_id is not None and int(tid) == int(exclude_thread_id):
                continue
            if data.get("status") == "closed" or data.get("archived") \
                    or int(tid) in gone:
                continue
            if my_project is not None and router is not None:
                other_proj = router.project_for(home, int(tid), include_disabled=True)
                if other_proj is not None and other_proj.key != my_project.key:
                    continue
            for link in data.get("links") or []:
                if not isinstance(link, dict):
                    continue
                if link.get("role") != "work" or (link.get("status") or "open") != "open":
                    continue
                link_ref = str(link.get("ref") or "").strip()
                if target_key is not None:
                    if self._github_item_key(link_ref) == target_key:
                        return int(tid)
                elif link_ref == target_norm:
                    return int(tid)
        return None

    @staticmethod
    def _issue_url(issue: Any, repo: str) -> str:
        """The canonical issue URL for a PR's ``Closes``/``Part of`` parent (#979)."""
        if issue is None or issue == "":
            return ""
        if isinstance(issue, bool):
            return ""
        text = str(issue).strip()
        if text.isdigit() or (text.startswith("#") and text[1:].isdigit()):
            number = int(text.lstrip("#"))
            return f"https://github.com/{repo}/issues/{number}" if number > 0 else ""
        from swarmly.state.approvals import parse_github_item
        item = parse_github_item(text)
        if item is not None:
            return f"https://github.com/{item[0]}/issues/{int(item[1])}"
        return ""

    async def link_pr(self, thread_id: int, repo: str, number: int, *,
                      title: str = "", url: str = "", issue: Any = "",
                      by: str = "github") -> bool:
        """Link a newly opened PR as open ``work`` in *thread_id* without a token turn (#894).

        *issue* is the issue the PR belongs to (its number, ``#N`` or URL), recorded on the
        link so a move carries that issue's PRs and no other issue's (#979).
        """
        store = self.store
        if store is None or not getattr(store, "ready", False) or thread_id is None \
                or not store.holds_lease():
            return False
        repo_s = str(repo or "").strip()
        if not repo_s or number is None:
            return False
        ref = str(url or "").strip() or f"https://github.com/{repo_s}/pull/{int(number)}"
        target_key = self._github_item_key(ref) or (repo_s.lower(), int(number))
        from swarmly.state.records import Link, RecordError, Topic, now_iso
        async with self.topic_lock:
            await store.refresh()
            current = store.read(K.topic(int(thread_id)))
            if not current or current.get("status") == "closed" \
                    or current.get("archived"):
                return False
            try:
                topic = Topic.from_dict(current)
            except RecordError as exc:
                logger.warning("registry: cannot link PR in topic %s: %s", thread_id, exc)
                return False
            for existing in topic.links:
                if self._github_item_key(existing.ref) == target_key:
                    parent_issue = self._issue_url(issue, repo_s)
                    if parent_issue and not getattr(existing, "issue", ""):
                        existing.issue = parent_issue
                        existing.updated_by, existing.updated_at = by, now_iso(self.clock)
                        result = await store.write(
                            K.topic(int(thread_id)),
                            Topic.from_dict(topic.to_dict()).to_dict())
                        if result.applied:
                            await self._clear_waiting_for_refs([ref])
                        return bool(result.applied)
                    return False
            if self._open_work_topic(ref, exclude_thread_id=int(thread_id)) is not None:
                return False
            stamp = now_iso(self.clock)
            label = str(title or "").strip() or f"#{int(number)}"
            parent_issue = self._issue_url(issue, repo_s)
            link = Link(
                id=topic.next_link_id(), provider="github", kind="pr", ref=ref,
                role="work", title=label, issue=parent_issue, status="open",
                phase="review", phase_at=stamp,
                added_by=by, added_at=stamp, updated_by=by, updated_at=stamp,
            )
            link.validate()
            topic.links.append(link)
            result = await store.write(K.topic(int(thread_id)),
                                       Topic.from_dict(topic.to_dict()).to_dict())
            if result.applied:
                logger.info("registry: linked PR %s#%s into topic %s", repo_s, number, thread_id)
                await self._clear_waiting_for_refs([ref])
            return bool(result.applied)

    def _topic_title(self, chat_id: int, thread_id: int) -> str:
        topics_mem = getattr(self.channel, "topics", None)
        if topics_mem is not None and chat_id:
            name = topics_mem.name(int(chat_id), int(thread_id))
            if name:
                return str(name).strip()
        store = self.store
        if store is not None:
            data = store.read(K.topic(int(thread_id)))
            if isinstance(data, dict) and data.get("title"):
                return str(data["title"]).strip()
        return ""

    def open_work_items(self, thread_id: int) -> List[Dict[str, str]]:
        """Open ``work`` links in *thread_id* (#949)."""
        store = self.store
        if store is None:
            return []
        data = store.read(K.topic(int(thread_id)))
        if not isinstance(data, dict) or data.get("status") == "closed" \
                or data.get("archived"):
            return []
        items: List[Dict[str, str]] = []
        for link in data.get("links") or []:
            if not isinstance(link, dict):
                continue
            if link.get("role") != "work" or (link.get("status") or "open") != "open":
                continue
            ref = str(link.get("ref") or "").strip()
            if not ref:
                continue
            items.append({
                "ref": ref,
                "title": str(link.get("title") or "").strip(),
                "phase": str(link.get("phase") or "").strip(),
                "kind": str(link.get("kind") or "").strip(),
            })
        return items

    def eligible_move_targets(self, source_thread_id: int) -> List[Tuple[int, str]]:
        """Open, same-project topics that can receive a moved item from *source_thread_id* (#949)."""
        store = self.store
        if store is None:
            return []
        gone = self._gone | self._closed
        router = getattr(self.channel, "router", None)
        home = int(self.channel.config.identity.home_channel_id or 0)
        src_proj = (router.project_for(home, int(source_thread_id), include_disabled=True)
                    if router is not None else None)
        inbox_fn = getattr(self.channel, "_admin_inbox_topic", None)
        inbox_tid = inbox_fn() if callable(inbox_fn) else None
        pulse_fn = getattr(self.channel, "_is_pulse", None)
        topics_mem = getattr(self.channel, "topics", None)
        out: List[Tuple[int, str]] = []
        for tid, data in self._topic_records():
            if int(tid) == int(source_thread_id):
                continue
            if data.get("status") == "closed" or data.get("archived") \
                    or int(tid) in gone:
                continue
            if inbox_tid is not None and int(tid) == int(inbox_tid):
                continue
            if callable(pulse_fn) and home and pulse_fn(home, int(tid)):
                continue
            home_check = getattr(self.channel, "_is_home_topic", None)
            if callable(home_check):
                try:
                    if home_check(home, int(tid)):
                        continue
                except Exception:                  # noqa: BLE001 - unknown is not home
                    pass
            if src_proj is not None and router is not None:
                tgt_proj = router.project_for(home, int(tid), include_disabled=True)
                if tgt_proj is not None and tgt_proj.key != src_proj.key:
                    continue
            title = (str(data.get("title") or "").strip()
                     or (topics_mem.name(home, int(tid)) if topics_mem and home else "")
                     or f"Topic {tid}")
            out.append((int(tid), title))
        return out

    def duplicate_work_links(self) -> List[Dict[str, Any]]:
        """Open GitHub items that have an open work link in more than one topic (#979)."""
        store = self.store
        if store is None:
            return []
        home = int(self.channel.config.identity.home_channel_id or 0)
        gone = self._gone | self._closed
        groups: Dict[Any, Dict[str, Any]] = {}
        for tid, data in self._topic_records():
            if data.get("status") == "closed" or data.get("archived") \
                    or int(tid) in gone:
                continue
            for link in data.get("links") or []:
                if not isinstance(link, dict) or link.get("role") != "work" \
                        or (link.get("status") or "open") != "open":
                    continue
                ref = str(link.get("ref") or "").strip()
                if not ref:
                    continue
                key = self._github_item_key(ref) or ("ref", ref)
                entry = groups.setdefault(key, {
                    "key": list(key) if isinstance(key, tuple) else key,
                    "ref": ref, "label": str(link.get("title") or ref), "topics": [],
                    "_seen": set(),
                })
                if int(tid) in entry["_seen"]:
                    continue
                entry["_seen"].add(int(tid))
                title = (self._topic_title(home, int(tid))
                         if home else "") or str(data.get("title") or f"Topic {tid}")
                entry["topics"].append({"id": int(tid), "title": title})
        out = []
        for entry in groups.values():
            if len(entry["topics"]) < 2:
                continue
            entry.pop("_seen", None)
            out.append(entry)
        out.sort(key=lambda row: (str(row["label"]), str(row["ref"])))
        return out

    async def resolve_duplicate_work_link(self, keep_thread_id: int, ref: str, *,
                                          by: str = "admin") -> Tuple[bool, str]:
        """Keep *ref* as open work in *keep_thread_id*; other open links become references."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False, "Store is not ready or this bot does not hold the lease."
        from swarmly.state.records import Change, RecordError, Topic, now_iso
        target_key = self._github_item_key(ref)
        target_norm = str(ref or "").strip()

        def _matches(link_ref: str) -> bool:
            if target_key is not None:
                return self._github_item_key(link_ref) == target_key
            return str(link_ref or "").strip() == target_norm

        async with self.topic_lock:
            await store.refresh()
            gone = self._gone | self._closed
            keep_raw = store.read(K.topic(int(keep_thread_id)))
            if not isinstance(keep_raw, dict) or keep_raw.get("status") == "closed" \
                    or keep_raw.get("archived") \
                    or int(keep_thread_id) in gone:
                return False, "Facts changed: the chosen topic is closed or gone."
            try:
                keep_topic = Topic.from_dict(keep_raw)
            except RecordError as exc:
                return False, f"Invalid topic record: {exc}"
            keep_link = next(
                (l for l in keep_topic.links
                 if l.role == "work" and (l.status or "open") == "open"
                 and _matches(l.ref)), None)
            if keep_link is None:
                return False, "Facts changed: item is no longer open work in the chosen topic."
            stamp = now_iso(self.clock)
            writes: List[Tuple[str, Dict[str, Any]]] = []
            originals: List[Tuple[str, Dict[str, Any]]] = []
            others = 0
            for tid, data in self._topic_records():
                if int(tid) == int(keep_thread_id) or data.get("status") == "closed" \
                        or data.get("archived") \
                        or int(tid) in gone:
                    continue
                try:
                    topic = Topic.from_dict(data)
                except RecordError:
                    continue
                changed = False
                for link in topic.links:
                    if link.role != "work" or (link.status or "open") != "open" \
                            or not _matches(link.ref):
                        continue
                    topic.history.append(Change(
                        at=stamp, field="status", old="work", to="reference", by=by,
                        link=link.id))
                    link.role = "reference"
                    link.status = None
                    link.phase = None
                    link.phase_at = None
                    link.assignees = []
                    link.updated_by, link.updated_at = by, stamp
                    changed = True
                    others += 1
                if changed:
                    originals.append((K.topic(int(tid)), data))
                    writes.append((K.topic(int(tid)),
                                   Topic.from_dict(topic.to_dict()).to_dict()))
            if writes:
                write_many = getattr(store, "write_many", None)
                try:
                    if callable(write_many):
                        results = await write_many(writes)
                        if len(results) != len(writes) or not all(
                                getattr(r, "applied", False) for r in results):
                            for (okey, oval), result in zip(originals, results):
                                if getattr(result, "applied", False):
                                    await store.write(okey, oval)
                            return False, "Save failed; no duplicate link was changed."
                    else:
                        done: List[Tuple[str, Dict[str, Any]]] = []
                        for (wkey, wval), (okey, oval) in zip(writes, originals):
                            result = await store.write(wkey, wval)
                            if not getattr(result, "applied", True):
                                for dkey, dval in done:
                                    await store.write(dkey, dval)
                                return False, "Save failed; no duplicate link was changed."
                            done.append((okey, oval))
                except Exception as exc:           # noqa: BLE001
                    return False, f"Save failed ({exc}); no duplicate link was changed."
            home = int(self.channel.config.identity.home_channel_id or 0)
            title = self._topic_title(home, int(keep_thread_id)) \
                or keep_topic.title or f"Topic {keep_thread_id}"
            label = keep_link.title or keep_link.ref
            extra = f" ({others} other link(s) now reference)" if others else ""
            return True, f"Kept {label} in «{title}»{extra}."

    async def link_as_reference(self, thread_id: int, ref: str, *,
                                title: str = "", by: str = "admin") -> Tuple[bool, str]:
        """Link *ref* as ``reference`` in *thread_id* (#949)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False, "Store is not ready or this bot does not hold the lease."
        from swarmly.state.links import LinkLine
        home = int(self.channel.config.identity.home_channel_id or 0)
        name = (self.channel.topics.name(home, int(thread_id))
                if getattr(self.channel, "topics", None) and home else "") or ""
        async with self.topic_lock:
            ops = self._ops(int(thread_id))
            await store.refresh()
            topic = ops.topic(int(thread_id), name)
            done = ops.apply(topic, [LinkLine(ref=ref, role="reference", title=title)], by)
            if done and str(done[0]).startswith("refused:"):
                return False, str(done[0])
            saved = await ops.save(int(thread_id), topic)
            return (True, "linked") if saved else (False, "Could not save topic record.")

    def open_work_topic(self, ref: str) -> Optional[int]:
        """The open topic whose work link already holds *ref*, or None."""
        return self._open_work_topic(ref)

    async def set_topic_subject(self, thread_id: int, subject: str, *,
                                by: str = "admin", source: str = "github") -> bool:
        """Set a topic's main subject from the issue when it opens (lease holder, #1019)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or thread_id is None \
                or not store.holds_lease():
            return False
        from swarmly.state.links import SUBJECT_CAP, clean_subject
        from swarmly.state.records import Change, RecordError, Topic, now_iso
        text = clean_subject(subject)
        if not text or len(text) > SUBJECT_CAP:
            return False
        async with self.topic_lock:
            await store.refresh()
            current = store.read(K.topic(int(thread_id)))
            if not isinstance(current, dict):
                return False
            try:
                topic = Topic.from_dict(current)
            except RecordError:
                return False
            old = topic.subject
            topic.subject, topic.subject_source = text, str(source or "github")
            topic.history.append(Change(at=now_iso(self.clock), field="subject",
                                        old=old or None, to=text, by=by))
            result = await store.write(K.topic(int(thread_id)),
                                       Topic.from_dict(topic.to_dict()).to_dict())
            return bool(getattr(result, "applied", result))

    def note_admin_subject(self, chat_id: int, thread_id: Optional[int], subject: str,
                           author_id: Optional[int] = None) -> bool:
        """The admin's ``/topic subject``: applied here as holder, else requested (#1019)."""
        store = self.store
        if store is None or not store.ready or thread_id is None \
                or int(chat_id) != int(self.channel.config.identity.home_channel_id or 0):
            return False
        from swarmly.state.links import SUBJECT_CAP, SubjectLine, clean_subject
        text = clean_subject(subject)
        if not text or len(text) > SUBJECT_CAP:
            return False
        line = SubjectLine(text)
        by = f"admin:{author_id}" if author_id is not None else "admin"
        if store.holds_lease():
            self._spawn(self._apply_topic_lines(chat_id, int(thread_id), [line], [],
                                                by, [], wake=False))
            return True
        if self._may_coordinate_topic(chat_id, int(thread_id)):
            self._spawn(self._write_request(chat_id, int(thread_id), [line], [], by, []))
            return True
        return False

    async def link_work_item(self, thread_id: int, ref: str, *,
                             title: str = "", by: str = "admin",
                             reason: str = "",
                             depends_on: Optional[List[str]] = None,
                             deps_error: str = "",
                             placement: str = "") -> Tuple[bool, str]:
        """Link *ref* as open work in *thread_id* (admin approval and duplicate checks apply)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False, "Store is not ready or this bot does not hold the lease."
        from swarmly.state.links import LinkLine
        from swarmly.state.records import RecordError, clean_reason
        home = int(self.channel.config.identity.home_channel_id or 0)
        name = (self.channel.topics.name(home, int(thread_id))
                if getattr(self.channel, "topics", None) and home else "") or ""
        async with self.topic_lock:
            ops = self._ops(int(thread_id))
            await store.refresh()
            await self.ensure_legacy_approvals()
            topic = ops.topic(int(thread_id), name)
            work_line = LinkLine(ref=ref, role="work", title=title)
            await self._ensure_inherited_approvals(
                topic, [work_line], ops.repo_for(topic)
                or self.registry._repo(int(thread_id)) or "")
            start = len(topic.history)
            done = ops.apply(topic, [work_line], by)
            if done and str(done[0]).startswith("refused"):
                return False, str(done[0]).split(":", 1)[-1].strip()
            link = next((item for item in topic.links if item.role == "work" and (
                item.ref == ref or (self._github_item_key(item.ref) is not None
                                    and self._github_item_key(item.ref)
                                    == self._github_item_key(ref)))), None)
            if link is not None:
                reason_text = clean_reason(reason)
                if reason_text:
                    link.reason = reason_text
                if depends_on is not None:
                    link.depends_on = [str(dep) for dep in depends_on]
                if deps_error:
                    link.deps_error = clean_reason(deps_error)
                if placement:
                    link.placement = str(placement)
            try:
                saved = await ops.save(int(thread_id), topic)
            except (RecordError, ValueError) as exc:
                return False, str(exc)
            if not saved:
                return False, "Could not save topic record."
            await self._carry_done_to_tracking(thread_id,
                                               self._done_links(topic, start), by)
            return True, "linked"

    async def link_tracking_item(self, thread_id: int, ref: str, *,
                                 title: str = "", by: str = "transport",
                                 reason: str = "") -> Tuple[bool, str]:
        """Link *ref* as the topic's ``tracking`` issue from code (#1071).

        Code groups approved steps under a tracking issue the admin may not have approved
        itself; this records the grouping only and never approves the tracking issue.
        """
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False, "Store is not ready or this bot does not hold the lease."
        from swarmly.state.links import LinkLine
        from swarmly.state.records import RecordError, clean_reason
        home = int(self.channel.config.identity.home_channel_id or 0)
        name = (self.channel.topics.name(home, int(thread_id))
                if getattr(self.channel, "topics", None) and home else "") or ""
        async with self.topic_lock:
            ops = self._ops(int(thread_id))
            await store.refresh()
            topic = ops.topic(int(thread_id), name)
            line = LinkLine(ref=ref, role="tracking", title=title)
            start = len(topic.history)
            done = ops.apply(topic, [line], by, enforce_approval=False)
            if done and str(done[0]).startswith("refused"):
                return False, str(done[0]).split(":", 1)[-1].strip()
            reason_text = clean_reason(reason)
            if reason_text:
                link = next((item for item in topic.links if item.role == "tracking" and (
                    item.ref == ref or (self._github_item_key(item.ref) is not None
                                        and self._github_item_key(item.ref)
                                        == self._github_item_key(ref)))), None)
                if link is not None:
                    link.reason = reason_text
            try:
                saved = await ops.save(int(thread_id), topic)
            except (RecordError, ValueError) as exc:
                return False, str(exc)
            if not saved:
                return False, "Could not save topic record."
            await self._carry_done_to_tracking(thread_id,
                                               self._done_links(topic, start), by)
            return True, "linked"

    async def update_work_dependencies(self, thread_id: int, ref: str, *,
                                       depends_on: Optional[List[str]] = None,
                                       deps_error: Optional[str] = None) -> bool:
        """Set or clear a work link's dependency wait fields (#1071)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False
        from swarmly.state.records import RecordError, Topic
        async with self.topic_lock:
            await store.refresh()
            current = store.read(K.topic(int(thread_id)))
            if not isinstance(current, dict):
                return False
            try:
                topic = Topic.from_dict(current)
            except RecordError:
                return False
            key = self._github_item_key(ref)
            target = str(ref or "").strip()
            link = next((item for item in topic.links if item.role == "work" and (
                key is not None and self._github_item_key(item.ref) == key
                or key is None and item.ref == target)), None)
            if link is None:
                return False
            if depends_on is not None:
                link.depends_on = [str(dep) for dep in depends_on]
            if deps_error is not None:
                link.deps_error = str(deps_error or "")[:240]
            try:
                result = await store.write(K.topic(int(thread_id)),
                                           Topic.from_dict(topic.to_dict()).to_dict())
            except (RecordError, ValueError):
                return False
            return bool(getattr(result, "applied", result))

    async def move_work_item(
        self, source_thread_id: int, target_thread_id: int, ref: str, *,
        by: str = "admin", expected_phase: str = "", _locked: bool = False,
        reason: str = "", placement: str = "",
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Atomically move *ref* (and its PRs/owed rows) from *source* to *target* (#949).

        *_locked* is for callers already holding ``topic_lock`` (the admin's typed link).
        """
        store = self.store
        if store is None or not getattr(store, "ready", False) or not store.holds_lease():
            return False, "Store is not ready or this bot does not hold the lease.", {}
        if int(source_thread_id) == int(target_thread_id):
            return False, "Source and target topic are the same.", {}
        home = int(self.channel.config.identity.home_channel_id or 0)
        checker = getattr(self.channel, "_is_home_topic", None)
        if callable(checker):
            try:
                if checker(home, int(target_thread_id)):
                    return (False, "Target topic is the home topic; work cannot be moved "
                                   "there.", {})
            except Exception:                      # noqa: BLE001 - unknown is not home
                pass
        router = getattr(self.channel, "router", None)
        if router is not None and home:
            src_proj = router.project_for(home, int(source_thread_id), include_disabled=True)
            tgt_proj = router.project_for(home, int(target_thread_id), include_disabled=True)
            if src_proj is not None and tgt_proj is not None and src_proj.key != tgt_proj.key:
                return (False,
                        f"Cannot move between different projects ({src_proj.key} vs {tgt_proj.key}).",
                        {})
        from swarmly.state.records import (Assignment, Change, Link, RecordError, Topic,
                                           clean_reason, now_iso)
        reason_text = clean_reason(reason)
        target_key = self._github_item_key(ref)
        target_norm = str(ref or "").strip()

        def _matches(link_ref: str) -> bool:
            if target_key is not None:
                return self._github_item_key(link_ref) == target_key
            return str(link_ref or "").strip() == target_norm

        async with (contextlib.nullcontext() if _locked else self.topic_lock):
            await store.refresh()
            gone = self._gone | self._closed
            if int(target_thread_id) in gone:
                return False, "Target topic is closed or gone.", {}
            src_raw = store.read(K.topic(int(source_thread_id)))
            if not isinstance(src_raw, dict):
                return False, "Facts changed: source topic record no longer exists.", {}
            if isinstance(src_raw, dict) and src_raw.get("archived"):
                return False, "Source topic is archived; restore it first.", {}
            tgt_raw = store.read(K.topic(int(target_thread_id)))
            if isinstance(tgt_raw, dict) and (tgt_raw.get("status") == "closed"
                                              or tgt_raw.get("archived")):
                return False, "Target topic is closed.", {}
            try:
                src_topic = Topic.from_dict(src_raw)
                tgt_name = ((self.channel.topics.name(home, int(target_thread_id))
                             if getattr(self.channel, "topics", None) and home else "")
                            or f"Topic {target_thread_id}")
                stamp = now_iso(self.clock)
                tgt_topic = (Topic.from_dict(tgt_raw) if isinstance(tgt_raw, dict)
                             else Topic(topic_id=int(target_thread_id), chat_id=home,
                                        title=tgt_name, status="open",
                                        opened_by=by, opened_at=stamp))
            except RecordError as exc:
                return False, f"Invalid topic record: {exc}", {}

            src_link = next(
                (l for l in src_topic.links
                 if l.role == "work" and (l.status or "open") == "open" and _matches(l.ref)),
                None,
            )
            if src_link is None:
                return False, "Facts changed: item is no longer open work in the source topic.", {}
            if expected_phase and str(src_link.phase or "") != expected_phase:
                return (False,
                        f"Facts changed: item phase is now {src_link.phase} (was {expected_phase}).",
                        {})

            # Identify linked PRs in source_topic belonging to this item. A PR that
            # records its issue moves only with that issue; legacy PR links fall back to
            # the old sole-issue/title rule (#979).
            open_non_pr = [l for l in src_topic.links
                           if l.role == "work" and (l.status or "open") == "open"
                           and l.kind != "pr"]
            item_num_tag = f"#{target_key[1]}" if target_key else ""
            to_move = [src_link]
            if src_link.kind != "pr":
                for pr_link in src_topic.links:
                    if pr_link is src_link or pr_link.kind != "pr":
                        continue
                    if pr_link.role != "work" or (pr_link.status or "open") != "open":
                        continue
                    parent = str(getattr(pr_link, "issue", "") or "").strip()
                    if parent:
                        parent_key = self._github_item_key(parent)
                        if target_key is not None and parent_key is not None:
                            if parent_key == target_key:
                                to_move.append(pr_link)
                        elif parent == str(src_link.ref or "").strip():
                            to_move.append(pr_link)
                        continue                        # a different issue's PR stays put
                    if len(open_non_pr) == 1 or (
                            item_num_tag and item_num_tag in (pr_link.title or "")):
                        to_move.append(pr_link)

            moved_refs: List[str] = []
            moved_phase = str(src_link.phase or "development")
            moved_title = str(src_link.title or src_link.ref)
            for item in to_move:
                moved_refs.append(item.ref)
                copied_assignees = [
                    Assignment(agent=a.agent, role=a.role,
                               assigned_by=a.assigned_by, assigned_at=a.assigned_at,
                               effort=getattr(a, "effort", ""),
                               effort_note=getattr(a, "effort_note", ""))
                    for a in item.assignees
                ]
                item_key = self._github_item_key(item.ref)
                moved_reason = reason_text or str(getattr(item, "reason", "") or "")
                existing_tgt = next(
                    (tl for tl in tgt_topic.links
                     if (self._github_item_key(tl.ref) == item_key if item_key
                         else tl.ref == item.ref)),
                    None,
                )
                moved_placement = (
                    str(placement or "").strip()
                    or ("admin" if (str(by or "").strip().lower() == "admin"
                                    or str(by or "").strip().lower().startswith("admin:"))
                        else str(getattr(item, "placement", "") or "")))
                if existing_tgt is not None:
                    existing_tgt.role = "work"
                    existing_tgt.status = "open"
                    existing_tgt.phase = item.phase or "development"
                    existing_tgt.phase_at = item.phase_at or stamp
                    existing_tgt.assignees = copied_assignees
                    if item.title:
                        existing_tgt.title = item.title
                    if getattr(item, "issue", ""):
                        existing_tgt.issue = item.issue
                    if moved_reason:
                        existing_tgt.reason = moved_reason
                    if moved_placement:
                        existing_tgt.placement = moved_placement
                    existing_tgt.depends_on = list(item.depends_on or ())
                    existing_tgt.deps_error = str(item.deps_error or "")
                    existing_tgt.updated_by = by
                    existing_tgt.updated_at = stamp
                else:
                    new_link = Link(
                        id=tgt_topic.next_link_id(), provider=item.provider, kind=item.kind,
                        ref=item.ref, role="work", title=item.title,
                        issue=getattr(item, "issue", ""), reason=moved_reason,
                        status="open",
                        phase=item.phase or "development", phase_at=item.phase_at or stamp,
                        assignees=copied_assignees, added_by=by, added_at=stamp,
                        updated_by=by, updated_at=stamp,
                        depends_on=list(item.depends_on or ()),
                        deps_error=str(item.deps_error or ""),
                        placement=moved_placement,
                    )
                    new_link.validate()
                    tgt_topic.links.append(new_link)

                # Leave a reference link in the old topic
                src_topic.history.append(Change(
                    at=stamp, field="status", old="work", to="reference", by=by, link=item.id))
                item.role = "reference"
                item.status = None
                item.phase = None
                item.phase_at = None
                item.reason = ""
                item.assignees = []
                item.depends_on = []
                item.deps_error = ""
                item.placement = ""
                item.updated_by = by
                item.updated_at = stamp

            src_out = Topic.from_dict(src_topic.to_dict()).to_dict()
            tgt_out = Topic.from_dict(tgt_topic.to_dict()).to_dict()
            src_k = K.topic(int(source_thread_id))
            tgt_k = K.topic(int(target_thread_id))

            write_many = getattr(store, "write_many", None)
            try:
                if callable(write_many):
                    results = await write_many([(src_k, src_out), (tgt_k, tgt_out)])
                    if len(results) != 2 or not all(getattr(r, "applied", False) for r in results):
                        if len(results) == 2:
                            if getattr(results[0], "applied", False) and not getattr(results[1], "applied", False):
                                await store.write(src_k, src_raw)
                            elif getattr(results[1], "applied", False) and not getattr(results[0], "applied", False):
                                await store.write(tgt_k, tgt_raw)
                        return False, "Save failed; neither topic was changed.", {}
                else:
                    r1 = await store.write(src_k, src_out)
                    if not getattr(r1, "applied", True):
                        return False, "Save failed; neither topic was changed.", {}
                    r2 = await store.write(tgt_k, tgt_out)
                    if not getattr(r2, "applied", True):
                        await store.write(src_k, src_raw)
                        return False, "Save failed; neither topic was changed.", {}
            except Exception as exc:                  # noqa: BLE001
                return False, f"Save failed ({exc}); neither topic was changed.", {}

            await self._clear_waiting_for_refs(moved_refs)
            owed_warning = ""
            owed_fn = getattr(self.channel, "owed_move_item", None)
            if callable(owed_fn):
                try:
                    owed_fn(moved_refs, int(source_thread_id), int(target_thread_id))
                except Exception as exc:                  # noqa: BLE001
                    logger.warning("owed: could not move rows for %s", moved_refs, exc_info=True)
                    owed_warning = f"Owed rows were not moved ({exc})."
            build_fn = getattr(self.channel, "build_move_item", None)
            if callable(build_fn):
                try:
                    await build_fn(moved_refs, int(source_thread_id),
                                   int(target_thread_id))
                except Exception:                  # noqa: BLE001 - move stands
                    logger.warning("build: could not move build records for %s",
                                   moved_refs, exc_info=True)
            return True, "moved", {
                "title": moved_title,
                "phase": moved_phase,
                "moved_refs": moved_refs,
                "owed_warning": owed_warning,
            }

    async def move_admin_requested_items(self, refs: list, chat_id: int,
                                         thread_id: Optional[int],
                                         author_id: Optional[int]) -> List[str]:
        """Move open work to the topic where the admin's clear request was typed (#979)."""
        store = self.store
        if store is None or not getattr(store, "ready", False) \
                or not store.holds_lease() or thread_id is None:
            return []
        by = f"admin:{author_id}" if author_id is not None else "admin"
        moved: List[str] = []
        for repo, number in refs or ():
            ref = f"https://github.com/{repo}/issues/{int(number)}"
            owner = self._open_work_topic(ref, exclude_thread_id=int(thread_id))
            if owner is None:
                continue
            ok, _msg, info = await self.move_work_item(
                int(owner), int(thread_id), ref, by=by)
            if not ok:
                continue
            label = str((info or {}).get("title") or f"#{int(number)}")
            await self._post_move_notices(chat_id, int(owner), int(thread_id), label,
                                          source=True, target=True)
            moved.append(label)
        return moved

    def _move_notice_texts(self, chat_id: int, source_tid: int, target_tid: int,
                           label: str) -> Tuple[str, str]:
        from swarmly.github.monitor_text import safe_title
        item = safe_title(str(label or "item").strip())
        src_title = safe_title(self._topic_title(chat_id, int(source_tid))
                               or "the previous topic")
        tgt_title = safe_title(self._topic_title(chat_id, int(target_tid))
                               or "the target topic")
        return (f"↪ Moved {item} to «{tgt_title}» (left as reference here).",
                f"📥 Moved {item} here from «{src_title}».")

    async def _post_move_notices(self, chat_id: int, source_tid: int, target_tid: int,
                                 label: str, *, source: bool = True,
                                 target: bool = True) -> Tuple[str, str]:
        src_text, tgt_text = self._move_notice_texts(
            chat_id, source_tid, target_tid, label)
        send = getattr(self.channel, "send", None)
        if callable(send):
            if source:
                try:
                    await send(src_text, chat_id=int(chat_id), thread_id=int(source_tid),
                               notice=True, address_peers=False)
                except Exception:                  # noqa: BLE001 - notice is best effort
                    logger.warning("registry: could not post the source move notice",
                                   exc_info=True)
            if target:
                try:
                    await send(tgt_text, chat_id=int(chat_id), thread_id=int(target_tid),
                               notice=True, address_peers=False)
                except Exception:                  # noqa: BLE001
                    logger.warning("registry: could not post the target move notice",
                                   exc_info=True)
        return src_text, tgt_text

    def note_pin(self, chat_id: int, thread_id: Optional[int], refs: list,
                 author_id: Optional[int]) -> None:
        """The admin's ``/topic #N`` (the lease holder): an explicit work link to each item in
        this topic, set by the admin, so registry routing sends its notices here too.

        If the item is open work in another topic, the same atomic move as the move card
        runs instead (#979).
        """
        store = self.store
        if store is None or not store.ready or thread_id is None or not refs \
                or not store.holds_lease():
            return
        if int(chat_id) != int(self.channel.config.identity.home_channel_id or 0):
            return
        from swarmly.state.links import LinkLine, parse_lines, parse_ref
        by = f"admin:{author_id}" if author_id is not None else "admin"
        name = self.channel.topics.name(chat_id, thread_id) or ""

        async def record() -> None:
            from swarmly.state.records import now_iso
            refusals: List[Tuple[str, str]] = []
            moved: List[Tuple[int, str, Dict[str, Any]]] = []
            try:
                pending = list(refs)
                home_check = getattr(self.channel, "_is_home_topic", None)
                if callable(home_check):
                    try:
                        in_home = bool(home_check(int(chat_id), int(thread_id)))
                    except Exception:              # noqa: BLE001
                        in_home = False
                    if in_home:
                        refusals = [
                            (f"LINK: {ref} as work",
                             "work cannot be linked in the home topic; route the issue "
                             "to a work topic")
                            for ref in pending]
                        pending = []
                async with self.topic_lock:
                    ops = self._ops(thread_id)
                    await store.refresh()
                    await self.ensure_legacy_approvals()
                    topic = ops.topic(thread_id, name)
                    await self.note_admin_approvals(
                        " ".join(pending), chat_id, thread_id, author_id,
                        default_repo=ops.repo_for(topic) or "", clear_only=False)
                    remaining: List[str] = []
                    repo = ops.repo_for(topic) or self.registry._repo(thread_id)
                    for ref in pending:
                        parsed = parse_ref(ref, repo=repo)
                        owner = (self._open_work_topic(parsed.ref, exclude_thread_id=thread_id)
                                 if parsed is not None else None)
                        if owner is not None:
                            ok, _msg, info = await self.move_work_item(
                                int(owner), int(thread_id), parsed.ref, by=by, _locked=True)
                            if ok:
                                moved.append((int(owner), parsed.ref, info))
                                continue
                        remaining.append(ref)
                    if remaining:
                        if moved:
                            topic = ops.topic(thread_id, name)   # moved writes changed it
                        lines = parse_lines(
                            "\n".join(f"LINK: {ref} as work" for ref in remaining))
                        await self._ensure_inherited_approvals(topic, lines, repo)
                        start = len(topic.history)
                        done = ops.apply(topic, lines, by)
                        for line_i, said_i in zip(lines, done):
                            if isinstance(line_i, LinkLine) \
                                    and str(line_i.role or "").lower() in ("work", "tracking") \
                                    and not str(said_i).startswith("refused"):
                                self._add_topic_roots(topic, [line_i.ref], repo or "")
                        refusals = self._line_refusals(lines, done)
                        stamp = now_iso(self.clock)
                        for ref in remaining:
                            link = ops.find(topic, ref)
                            if link is not None:            # the admin's link wins routing
                                link.added_by, link.added_at = by, stamp
                                link.updated_by, link.updated_at = by, stamp
                        saved = await ops.save(thread_id, topic)
                        if saved:
                            logger.info("registry: /topic in %s: %s",
                                        thread_id, "; ".join(done))
                            await self._carry_done_to_tracking(
                                thread_id, self._done_links(topic, start), by)
                    elif moved:
                        logger.info("registry: /topic in %s moved %s",
                                    thread_id, ", ".join(m[1] for m in moved))
            except Exception:                          # noqa: BLE001 - shadow: never fatal
                logger.warning("registry: /topic was not recorded", exc_info=True)
                return
            for owner, ref, info in moved:
                label = str((info or {}).get("title") or ref)
                await self._post_move_notices(int(chat_id), owner, int(thread_id),
                                              label, source=True, target=True)
            await self.report_refusals(chat_id, thread_id, refusals, wake=False)
        self._spawn(record())

    def _spawn(self, work: Any) -> None:
        try:
            task = asyncio.get_running_loop().create_task(work)
        except RuntimeError:                           # no loop: a test calling it directly
            work.close()
            logger.debug("registry: no event loop, so a topic record change was not made")
            return
        self._tasks = getattr(self, "_tasks", set())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def registry_facts(self, chat_id: int, thread_id: Optional[int]) -> str:
        """What the registry records for a topic, as a few lines for a new session's first
        prompt; the facts win over a handover's own claims. "" when nothing is recorded."""
        store = self.store
        if store is None or not store.ready or thread_id is None:
            return ""
        data = store.read(K.topic(thread_id)) or {}
        items = [self.registry._link_text(link) for link in data.get("links") or []
                 if link.get("added_by") != "legacy"]
        from swarmly.telegram import builds as builds_mod
        building = [builds_mod.describe_record(rec) for rec in
                    builds_mod.records_in_topic(store, chat_id, thread_id)]
        facts = items + [f"building {text}" for text in building]
        if not facts:
            return ""
        return ("[Recorded by the transport for this topic -- these facts win over anything a "
                "handover says: " + "; ".join(facts[:12]) + ".]")

    def registry_note(self, chat_id: int, thread_id: Optional[int]) -> str:
        """The coordinator's per-turn hint (the store lease holder, in a topic): how to record
        this topic's work, and what is recorded already. Empty for everyone else."""
        store = self.store
        if store is None or not store.ready or thread_id is None or not store.holds_lease():
            return ""
        if int(chat_id) != int(self.channel.config.identity.home_channel_id or 0):
            return ""
        data = store.read(K.topic(thread_id)) or {}
        items = [self.registry._link_text(link) for link in data.get("links") or []
                 if link.get("added_by") != "legacy"]
        from swarmly.telegram import builds as builds_mod
        building = [builds_mod.describe_record(rec) for rec in
                    builds_mod.records_in_topic(store, chat_id, thread_id)]
        parts = []
        if items:
            parts.append("Recorded here: " + "; ".join(items[:8]))
        if building:
            parts.append("Building: " + "; ".join(building[:8]))
        known = (". ".join(parts) + ".") if parts else \
            "Nothing is recorded for this topic yet."
        return ("\n\n[Topic registry, from the transport: record this topic's work with lines "
                "of their own -- `LINK: <#N|url> [as work|tracking|reference] [— title]`, "
                "`ASSIGN: @<bot> <#N|L1> as <role>`, `PHASE: <#N|L1> <research|design|"
                "development|review|qa|done|blocked>`. " + known + "]")

    #: At most this many GitHub calls per check.
    GITHUB_MAX_ITEMS = 30

    async def _reconcile_logged(self, store: Any) -> None:
        try:
            moved = await self.reconcile_github(store)
            if moved:
                logger.info("state: github moved %d work item(s)", moved)
        except Exception:                              # noqa: BLE001 - shadow: never fatal
            logger.warning("state: github reconcile failed", exc_info=True)

    async def reconcile_github(self, store: Any) -> int:
        """Move linked GitHub work items by where GitHub says they stand (the lease holder):
        merged or a closed issue -> done and closed; a closed, unmerged PR -> closed; an open
        PR still before review -> review. Returns how many items moved.

        At most :attr:`GITHUB_MAX_ITEMS` calls a check, spent on the links asked about longest
        ago (never asked first): items that stay open for weeks do not keep the rest from ever
        being checked (review). A topic record that cannot be read is skipped, not fatal."""
        import re
        from swarmly.github.client import GitHubClient
        from swarmly.state.records import Change, RecordError, Topic, now_iso
        github = getattr(self.channel.config, "github", None)
        client = GitHubClient(token_env=getattr(github, "token_env", None) or "GH_TOKEN")
        moved = 0
        # One call per item, whichever topics link it: (repo, number) and its (topic, link)s.
        wanted: Dict[str, Tuple[str, int, List[Tuple[int, Any]]]] = {}
        for topic_id, data in self._topic_records():
            if data.get("status") == "closed" or int(topic_id) in self._gone:
                continue
            if data.get("archived"):
                continue
            for link in data.get("links") or []:
                if link.get("provider") != "github" or link.get("role") != "work" \
                        or link.get("status") != "open":
                    continue
                ref = str(link.get("ref") or "")
                found = re.match(r"https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/(\d+)",
                                 ref)
                if found:
                    wanted.setdefault(ref, (found.group(1), int(found.group(2)), []))[2].append(
                        (int(topic_id), link.get("id")))
        order = sorted(wanted, key=lambda ref: (self._github_checked.get(ref, float("-inf")),
                                                ref))
        by_topic: Dict[int, Dict[Any, Any]] = {}
        item_states: Dict[Tuple[str, int], str] = {}
        files_by_ref: Dict[str, List[str]] = {}
        list_files = getattr(client, "pr_changed_files", None)
        for ref in order[:self.GITHUB_MAX_ITEMS]:
            repo, number, places = wanted[ref]
            self._github_checked[ref] = self.clock()
            answer = await asyncio.to_thread(client.ref_kind_state, repo, number)
            for topic_id, link_id in places:
                by_topic.setdefault(topic_id, {})[link_id] = answer
            if answer == ("merged", True) and callable(list_files):
                found_files = await asyncio.to_thread(list_files, repo, number)
                if isinstance(found_files, (list, tuple)):
                    files_by_ref[ref] = [str(path)[:200] for path in found_files
                                         if str(path or "").strip()][:200]
        for topic_id, states in sorted(by_topic.items()):
            async with self.topic_lock:
                await store.refresh()
                current = store.read(K.topic(topic_id))
                if not current:
                    continue
                try:
                    topic = Topic.from_dict(current)
                except RecordError as exc:
                    logger.warning("state: github check skipped topic %s: %s", topic_id, exc)
                    continue
                stamp = now_iso(self.clock)
                changed = relabels = 0
                for link in topic.links:
                    answer = states.get(link.id)
                    if answer is None or link.status != "open":
                        continue
                    state, is_pr = answer
                    own_item = self._github_item_key(link.ref)
                    if own_item is not None:
                        item_states[(str(own_item[0]).lower(), int(own_item[1]))] = \
                            str(state or "").lower()
                    if is_pr and getattr(link, "issue", ""):
                        parent_item = self._github_item_key(link.issue)
                        if parent_item is not None and str(state or "").lower() in (
                                "merged", "closed"):
                            item_states[(str(parent_item[0]).lower(),
                                         int(parent_item[1]))] = str(state or "").lower()
                    relabelled = bool(is_pr and link.kind != "pr")
                    if relabelled:
                        link.kind = "pr"                # linked by its short ref: it is a PR
                    phase, status = link.phase, link.status
                    if state == "merged" or (state == "closed" and not is_pr):
                        phase, status = "done", "closed"
                    elif state == "closed":
                        status = "closed"               # a PR closed without a merge
                    elif state == "open" and is_pr and \
                            link.phase in ("research", "design", "development"):
                        phase = "review"
                    if state == "merged" and is_pr and str(link.ref or "") in files_by_ref:
                        link.changed_files = list(files_by_ref[str(link.ref or "")])
                    if (phase, status) == (link.phase, link.status):
                        if relabelled:
                            link.updated_by, link.updated_at = "github", stamp
                            relabels += 1
                        continue
                    if phase != link.phase:
                        topic.history.append(Change(at=stamp, field="phase", old=link.phase,
                                                    to=phase, by="github", link=link.id))
                    if status != link.status:
                        topic.history.append(Change(at=stamp, field="status", old=link.status,
                                                    to=status, by="github", link=link.id))
                    if phase != link.phase:
                        link.phase_at = stamp
                    link.phase, link.status = phase, status
                    if link.role == "work" and (phase == "done" or status == "closed"):
                        for assignment in link.assignees:
                            assignment.effort = ""
                            assignment.effort_note = ""
                    link.updated_by, link.updated_at = "github", stamp
                    changed += 1
                if changed or relabels:
                    result = await store.write(K.topic(topic_id),
                                               Topic.from_dict(topic.to_dict()).to_dict())
                    if result.applied:
                        moved += changed
        from swarmly.telegram import builds as builds_mod
        if item_states or store.keys(K.BUILD_PREFIX):
            await builds_mod.settle_github(self.channel, store, client, item_states)
        release = getattr(self.channel, "_release_dependency_waits", None)
        if callable(release):
            try:
                await release(item_states)
            except Exception:                      # noqa: BLE001 - shadow: never fatal
                logger.warning("state: dependency release failed", exc_info=True)
        if moved:
            prune = getattr(self.channel, "_prune_handover_notes", None)
            if callable(prune):
                try:
                    await prune()
                except Exception:                  # noqa: BLE001 - shadow: never fatal
                    logger.warning("handover: pruning after GitHub close failed",
                                   exc_info=True)
        return moved

    REGISTRY_COMMANDS = ("link", "unlink", "phase")

    async def registry_command(self, event: Any) -> Optional[str]:
        """``/link @bot``, ``/unlink @bot``, ``/phase <ref|L1> <phase>`` from the admin, in a
        topic. None: not one of them; "": another bot answers; else the reply to post. The
        lease holder answers a bare one; a targeted one is answered by its target."""
        from swarmly.telegram.commands import parse_command
        parsed = parse_command(event.text or "")
        if not parsed or parsed[0] not in self.REGISTRY_COMMANDS:
            return None
        command, target = parsed
        me = str(self.channel.config.identity.name or "").lstrip("@").lower()
        store = self.store
        holder = store is not None and store.ready and store.holds_lease()
        if target is not None and target.lstrip("@").lower() != me:
            return ""
        if target is None and not holder:
            return ""
        if event.author_is_bot or not self.channel.config.is_admin(event.author_id):
            return "Only the admin changes a topic's links."
        if store is None or not store.ready:
            # /link #N still pins the item to this topic, as /topic does (channel.py).
            return ("The state store is not running here (state.backend), so the topic "
                    "registry keeps nothing.")
        if not holder:
            return "Only the bot holding the store's lease writes topic records; ask it."
        if event.thread_id is None:
            return f"/{command} works inside a topic."
        args = (event.text or "").split()[1:]            # the bot named in /link @bot stays
        async with self.topic_lock:
            return await self._registry_change(event, command, args, store)

    async def _registry_change(self, event: Any, command: str, args: list, store: Any) -> str:
        await store.refresh()
        await self.ensure_legacy_approvals()
        ops = self._ops(event.thread_id)
        topic = ops.topic(event.thread_id,
                          self.channel.topics.name(event.chat_id, event.thread_id) or "")
        await self.note_admin_approvals(
            event.text or "", event.chat_id, event.thread_id, event.author_id,
            default_repo=ops.repo_for(topic) or "", clear_only=False)
        by = f"admin:{event.author_id}" if event.author_id is not None else "admin"
        from swarmly.state.links import (LinkLine, PhaseLine, parse_lines_with_refusals,
                                         parse_ref)
        from swarmly.state.records import RecordError
        start = len(topic.history)
        try:
            if command == "link" and args:
                if args[0].startswith("@"):
                    said = ops.link_agent(topic, args[0].lstrip("@"), by)
                else:
                    lines, refused = parse_lines_with_refusals("LINK: " + " ".join(args))
                    if refused:
                        return "Not changed: " + "; ".join(f"{line} — {reason}"
                                                           for line, reason in refused)
                    home_check = getattr(self.channel, "_is_home_topic", None)
                    if callable(home_check) and any(
                            isinstance(line, LinkLine) and line.role == "work"
                            for line in lines):
                        try:
                            in_home = bool(home_check(event.chat_id,
                                                      int(event.thread_id)))
                        except Exception:          # noqa: BLE001
                            in_home = False
                        if in_home:
                            return ("Not changed: work cannot be linked in the home "
                                    "topic; route the issue to a work topic instead.")
                    ready = []
                    moved_links: List[Tuple[int, str, Dict[str, Any]]] = []
                    repo = ops.repo_for(topic) or self.registry._repo(event.thread_id)
                    for line in lines:
                        if isinstance(line, LinkLine) and line.role == "work":
                            parsed = parse_ref(line.ref, repo=repo)
                            owner = (self._open_work_topic(
                                parsed.ref, exclude_thread_id=event.thread_id)
                                if parsed is not None else None)
                            if owner is not None:
                                ok, msg, info = await self.move_work_item(
                                    int(owner), int(event.thread_id), parsed.ref,
                                    by=by, _locked=True)
                                if not ok:
                                    return f"Not changed: {msg}"
                                moved_links.append((int(owner), parsed.ref, info))
                                continue
                        ready.append(line)
                    if moved_links and not ready:
                        target_texts = []
                        for owner, ref, info in moved_links:
                            label = str((info or {}).get("title") or ref)
                            _src, tgt = await self._post_move_notices(
                                event.chat_id, owner, int(event.thread_id), label,
                                source=True, target=False)
                            target_texts.append(tgt)
                        return "\n".join(target_texts)
                    if moved_links:
                        topic = ops.topic(
                            event.thread_id,
                            self.channel.topics.name(event.chat_id, event.thread_id) or "")
                        start = len(topic.history)
                    default_repo = (repo or ops.repo_for(topic)
                                    or self.registry._repo(event.thread_id) or "")
                    await self._ensure_inherited_approvals(
                        topic, ready, default_repo)
                    done_list = ops.apply(topic, ready, by)
                    for line_i, said_i in zip(ready, done_list):
                        if isinstance(line_i, LinkLine) \
                                and str(line_i.role or "").lower() in ("work", "tracking") \
                                and not str(said_i).startswith("refused"):
                            self._add_topic_roots(topic, [line_i.ref], default_repo)
                    said = "; ".join(done_list) or "nothing to link"
            elif command == "unlink" and args:
                said = ops.unlink_agent(topic, args[0].lstrip("@"), by)
            elif command == "phase" and len(args) == 2:
                phase_line = PhaseLine(args[0], args[1].lower())
                await self._ensure_inherited_approvals(
                    topic, [phase_line], ops.repo_for(topic)
                    or self.registry._repo(event.thread_id) or "")
                said = "; ".join(ops.apply(topic, [phase_line], by))
            else:
                return ("Usage: /link @bot | /link <ref> [as work|reference|tracking], "
                        "/unlink @bot, /phase <ref|L1> <phase>")
        except ValueError as exc:
            return f"Not changed: {exc}"
        if said.startswith("refused"):
            if command == "phase" and len(args) == 2:
                from swarmly.state.links import PhaseLine
                refused_done = self._refused_phase_done_items(
                    topic, [PhaseLine(args[0], args[1].lower())], [said])
                self._settle_owed_items(refused_done)
                if refused_done:
                    await self._prune_handover_notes()
                    return (f"Not changed: {said} (settled owed rows for "
                            f"{', '.join(refused_done)})")
            return f"Not changed: {said}"
        try:
            saved = await ops.save(event.thread_id, topic)
        except (RecordError, ValueError) as exc:
            return f"Not changed: {exc}"
        if saved:
            from swarmly.telegram import builds as builds_mod
            if command == "unlink" and args:
                await builds_mod.hand_back(self.channel, store, agent=args[0].lstrip("@"),
                                           chat_id=event.chat_id,
                                           thread_id=int(event.thread_id))
            elif command == "phase" and len(args) == 2:
                await builds_mod.end_for_ref(self.channel, store, event.chat_id,
                                             event.thread_id, topic, args[0],
                                             args[1].lower())
            done_items = self._done_items(topic, start)
            self._settle_owed_items(done_items)
            if done_items:
                await self._prune_handover_notes()
            await self._carry_done_to_tracking(event.thread_id,
                                               self._done_links(topic, start), by)
            return f"Recorded: {said}"
        return "The store did not take the change; try again in a moment."

    # -- topics /cleanup keeps ----------------------------------------------------------
    def kept_topics(self) -> Set[int]:
        """The topics marked ``keep`` in the registry (``/cleanup keep``)."""
        out: Set[int] = set()
        for topic_id, record in self._topic_records():
            if isinstance(record, dict) and record.get("keep"):
                out.add(int(topic_id))
        return out

    async def set_topic_keep(self, chat_id: int, thread_id: int, keep: bool, by: str) -> str:
        """Mark (or unmark) a topic as one /cleanup never deletes. The lease holder writes."""
        store = self.store
        if store is None or not store.ready:
            return "the state store is not running here, so nothing can be kept"
        if not store.holds_lease():
            return "only the coordinator (the lease holder) writes topic records"
        async with self.topic_lock:
            ops = self._ops(thread_id)
            await store.refresh()
            topic = ops.topic(thread_id, self.channel.topics.name(chat_id, thread_id) or "")
            if bool(topic.keep) == bool(keep):
                return "already kept" if keep else "was not kept"
            # No history entry: an older bot validates history fields and would read the
            # whole record as broken. The log line keeps who did it.
            topic.keep = bool(keep)
            logger.info("registry: topic %s keep=%s by %s", thread_id, keep, by)
            if not await ops.save(thread_id, topic):
                return "the store did not take the change; try again in a moment"
        return "kept: /cleanup never deletes this topic" if keep else \
            "no longer kept: /cleanup may delete it once it is finished"

    # -- the pinned dashboard card ------------------------------------------------------
    def dashboard_cards(self) -> Optional[dict]:
        """alias -> the dashboard message each bot last created (``agent/<a>/dashboard``),
        or None while the store is not ready (the card waits rather than pin another)."""
        store = self.store
        if store is None or not store.ready:
            return None
        out = {}
        for key in store.keys("agent/"):
            if key.endswith("/dashboard"):
                value = store.read(key)
                mid = value.get("message_id") if isinstance(value, dict) else None
                if isinstance(mid, int):
                    out[key.split("/")[1]] = mid
        return out

    async def record_dashboard_card(self, message_id: int) -> None:
        store = self.store
        if store is None or not store.ready:
            return
        await store.write(K.agent(store.alias, "dashboard"), {"message_id": int(message_id)})

    # -- governance approvals (protected paths) ----------------------------------------
    def sync_approvals(self, store: Any) -> bool:
        """Mirror ``governance/approvals`` from the store to ``<state.dir>/approvals.json``."""
        if store is None or not store.ready:
            return False
        raw = store.read(K.GOVERNANCE_APPROVALS)
        if not isinstance(raw, dict):
            return False
        from swarmly.telegram.governance import normalize_approvals
        cleaned = normalize_approvals(raw)
        mirror = getattr(self.channel, "_mirror_approvals", None)
        if callable(mirror):
            return bool(mirror(cleaned))
        return False

    async def write_admin_inbox(self, thread_id: int, bound_by: int) -> bool:
        """Persist ``K.ADMIN_INBOX`` for offline/restarted bots (#950)."""
        store = self.store
        if store is None or not getattr(store, "ready", False):
            return False
        from swarmly.state.records import now_iso
        writer = getattr(store, "write", None)
        if not callable(writer):
            return False
        await writer(K.ADMIN_INBOX, {
            "thread_id": int(thread_id), "bound_by": int(bound_by),
            "via": "control", "at": now_iso(),
        })
        return True

    def sync_admin_inbox(self, store: Any) -> bool:
        """Adopt ``K.ADMIN_INBOX`` when bound by the admin and written by this bot."""
        if store is None or not getattr(store, "ready", False):
            return False
        raw = store.read(K.ADMIN_INBOX)
        if not isinstance(raw, dict):
            return False
        log = getattr(store, "log", None)
        entry = log.get(K.ADMIN_INBOX) if log is not None else None
        writer = str(getattr(entry, "writer", "") or "").strip().lower()
        adopt = getattr(self.channel, "_adopt_admin_inbox_from_store", None)
        if callable(adopt):
            return bool(adopt({**dict(raw), "_writer": writer}))
        return False

    # -- swarm-managed projects ----------------------------------------------------------
    def sync_projects(self, store: Any) -> bool:
        """Rebuild the channel's ProjectRouter when store ``project/<key>`` records change."""
        if store is None or not store.ready:
            return False
        rebuild = getattr(self.channel, "_rebuild_router", None)
        if not callable(rebuild) or not rebuild():
            return False
        notify = getattr(self.channel, "_on_roster_updated", None)
        if callable(notify):
            try:
                notify()
            except Exception:                      # noqa: BLE001 - a hook must not fail sync
                logger.warning("state: the roster-update hook failed", exc_info=True)
        return True

    # -- agent stats and drift (phase 8) -------------------------------------------------------
    def agent_stats(self) -> dict:
        """This bot's drift, as the store keeps it: score per live session, resets in the last
        day, the latest violations. Its own key, so the coordinator and the dashboard can read
        every bot's (docs/design/topic-registry.md, "Agent stats and drift")."""
        ledger = getattr(self.channel, "drift", None)
        if ledger is None:
            return {}
        ledger.fold_inbox()
        decision = ledger.decide()
        recent = [{"kind": r.kind, "severity": r.severity, "topic": r.topic,
                   "at": round(float(r.at))} for r in ledger.rows if not r.reset][-20:]
        return {"sessions": {t: list(v) for t, v in ledger.sessions().items()},
                "resets_24h": int(decision.resets_today), "violations": recent}

    async def sync_stats(self, store: Any) -> bool:
        """Write ``agent/<alias>/stats`` when it changed. True if written."""
        value = self.agent_stats()             # on the loop: the ledger has one writer
        if not value:
            return False
        key = K.agent(store.alias, "stats")
        if store.read(key) == value or (store.read(key) is None and not value["violations"]):
            return False
        return bool((await store.write(key, value)).applied)

    # -- the owed table (phase 3: shadow, then the store) -------------------------------------
    #: Closed rows stay in the store this short a time (#1112): long enough for a reader to
    #: see how a debt ended and for every bot's stale open copy to fold against it, then they
    #: leave the snapshot (the close stays in the op log). Kept slightly longer while any
    #: bot's key still holds the same row open (closed beats open only while the closed copy
    #: is there to be read; review).
    OWED_KEEP_CLOSED_SECONDS = 3600.0

    def _own_owed_rows(self, now: float, published: Optional[list] = None,
                       open_elsewhere: Optional[set] = None) -> list:
        """The rows this bot publishes under ``agent/<alias>/owed``.

        Every row it *holds* -- its state directory, whoever wrote the row, so a close
        or a stall it records on a peer's row reaches everyone -- folded with what it published
        before, so a lost state directory never empties the table (review). Closed rows go
        after ``OWED_KEEP_CLOSED_SECONDS``, unless another key still holds them open. #472:
        the store is the only table, so there is no mirror branch left."""
        from swarmly.telegram.owed import Row, fold
        store = self.channel.owed_store()
        before = []
        for data in published or []:
            try:
                before.append(Row.from_dict(data))
            except Exception:                      # noqa: BLE001 - one bad row
                logger.warning("state: an owed row this bot published is unreadable")
        held = store.held()
        ids = {row.id for row in held}
        # The directory is the truth for the ids it holds (a re-opened id replaces its
        # closed copy); what was published before only fills in ids it lost (review).
        rows = [row for row in fold(held + [r for r in before if r.id not in ids])
                if row.is_open
                or now - float(row.updated_at) <= self.OWED_KEEP_CLOSED_SECONDS
                or row.id in (open_elsewhere or set())]
        return sorted((row.to_dict() for row in rows), key=lambda row: str(row.get("kind", ""))
                      + str(row.get("item", "")) + str(row.get("debtor", ""))
                      + str(row.get("head", "")) + str(row.get("key_extra", "")))

    async def _owed_beat(self, store: Any, moment: float, done: list) -> None:
        try:
            if await self.sync_owed(store, moment):
                done.append("owed")
        except Exception as exc:                       # noqa: BLE001 - never fatal
            logger.warning("state: owed sync failed: %s", exc, exc_info=True)
            done.append("owed failed")

    @staticmethod
    def _owed_dicts(store: Any) -> Dict[str, list]:
        """key -> its rows as plain dicts, for every ``agent/<a>/owed`` key. On the loop. A
        value of the wrong shape is skipped, so one bad key never hides the table (review)."""
        out: Dict[str, list] = {}
        for key in list(store.keys("agent/")):
            if not key.endswith("/owed"):
                continue
            value = store.read(key)
            rows = value.get("rows") if isinstance(value, dict) else None
            if not isinstance(rows, list):
                if value is not None:
                    logger.warning("state: %s is not an owed table; skipping it", key)
                continue
            out[key] = [dict(data) for data in rows if isinstance(data, dict)]
        return out

    @staticmethod
    def _rows_of(tables: Dict[str, list], keep: Any) -> list:
        """Fresh Row objects for the tables ``keep(key)`` selects (a reader may change them)."""
        from swarmly.telegram.owed import Row
        rows = []
        for key, items in tables.items():
            if not keep(key):
                continue
            for data in items:
                try:
                    rows.append(Row.from_dict(data))
                except Exception:                      # noqa: BLE001 - one bad row
                    logger.warning("state: an owed row in %s is unreadable", key)
        return rows

    def _owed_tables(self) -> Dict[str, list]:
        """The store's owed tables: read fresh on the event loop; a reader on a worker thread
        (``asyncio.to_thread``) gets the copy the last read on the loop took, since the store's
        log is only ever changed there (review: iterating it from a thread raced its updates).
        Raises when the store is not ready, so the reader reports "cannot read" instead of
        "nothing is owed"."""
        store = self.store
        if store is None or not store.ready:
            raise RuntimeError("the state store is not ready")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            snapshot = getattr(self, "_owed_snapshot", None)
            if snapshot is None:
                raise RuntimeError("the store's owed rows are not read yet") from None
            return snapshot
        self._owed_snapshot = self._owed_dicts(store)
        return self._owed_snapshot

    def shared_owed_rows(self) -> list:
        """The other bots' rows, as the store holds them (``state.owed: store``)."""
        mine = K.agent(self.channel.config.identity.alias, "owed")
        return self._rows_of(self._owed_tables(), lambda key: key != mine)

    def published_owed_rows(self) -> list:
        """The rows this bot itself published (read for ids its directory lost)."""
        mine = K.agent(self.channel.config.identity.alias, "owed")
        return self._rows_of(self._owed_tables(), lambda key: key == mine)

    async def sync_owed(self, store: Any, now: float) -> bool:
        """Write ``agent/<alias>/owed`` when this bot's rows changed. True if written."""
        from swarmly.telegram.owed import Row, fold, reopen_window_seconds
        key = K.agent(store.alias, "owed")
        own = store.read(key)
        # A malformed own key is replaced, never a reason to stop publishing (#298 review).
        published = [r for r in (own.get("rows") if isinstance(own, dict) else None) or []
                     if isinstance(r, dict)]
        self._owed_snapshot = self._owed_dicts(store)
        open_elsewhere = {row.id for row in self._rows_of(self._owed_snapshot,
                                                          lambda other: other != key)
                          if row.is_open}
        owed_store = self.channel.owed_store()
        # #1112: a close another writer recorded becomes this bot's local closed copy, so
        # its stale open copy stops being republished and the closed row can be pruned.
        reconcile = getattr(owed_store, "reconcile_closures", None)
        if callable(reconcile):
            try:
                closed_by_id = {row.id: row for row in
                                fold(self._rows_of(self._owed_snapshot, lambda _k: True))
                                if not row.is_open}
                if closed_by_id:
                    own_states = {}
                    for data in published:
                        try:
                            own_row = Row.from_dict(data)
                        except Exception:              # noqa: BLE001 - one bad row
                            continue
                        own_states[own_row.id] = own_row.state
                    await asyncio.to_thread(reconcile, closed_by_id, own_states)
            except Exception:                          # noqa: BLE001 - a sync still runs
                logger.debug("state: could not reconcile owed closures", exc_info=True)
        rows = await asyncio.to_thread(self._own_owed_rows, now, published, open_elsewhere)
        value = {"rows": rows}
        unchanged = store.read(key) == value or (not rows and store.read(key) is None)
        if not unchanged:
            result = await store.write(key, value)
            if not result.applied:
                return False
        # Closed rows leave the local state directory once retention has passed; the closed
        # own-key copy (if another key still holds the row open) survives through `published`.
        prune = getattr(owed_store, "prune_closed", None)
        if callable(prune):
            keep_github = self.OWED_KEEP_CLOSED_SECONDS
            days_fn = getattr(self.channel, "max_age_days", None)
            days = 7.0
            if callable(days_fn):
                try:
                    days = days_fn()
                except Exception:                      # noqa: BLE001 - keep a 7d default
                    days = 7.0
            keep_github = max(keep_github, reopen_window_seconds(days))
            try:
                await asyncio.to_thread(prune, now=now,
                                        keep_seconds=self.OWED_KEEP_CLOSED_SECONDS,
                                        keep_github_seconds=keep_github)
            except Exception:                          # noqa: BLE001 - pruning waits a beat
                logger.debug("state: could not prune closed owed rows", exc_info=True)
        return not unchanged

    def owed_from_store(self) -> list:
        """Every bot's rows from the store, folded as the gitbus table is (owed.fold).

        Open rows whose ref is already closed or merged (#801) are left out: the brief and
        the desk read only live debts. The closed-state reader is the channel's local one
        (registry + learned GitHub state); a reader that cannot tell keeps the row.
        """
        from swarmly.telegram.owed import Row, fold
        store = self.store
        if store is None:
            return []
        rows = []
        for key in store.keys("agent/"):
            if key.endswith("/owed"):
                for data in (store.read(key) or {}).get("rows") or []:
                    try:
                        rows.append(Row.from_dict(data))
                    except Exception:                  # noqa: BLE001 - one bad row
                        logger.warning("state: an owed row in %s is unreadable", key)
        rows = fold(rows)
        closed = getattr(self.channel, "_owed_ref_closed", None)
        if callable(closed):
            kept = []
            for row in rows:
                try:
                    gone = bool(row.is_open and closed(row))
                except Exception:                  # noqa: BLE001 - unknown keeps the row
                    gone = False
                if not gone:
                    kept.append(row)
            rows = kept
        return rows

    def _owed_compare(self) -> str:
        """The open rows the store holds: the only table there is since #472."""
        try:
            rows = [row for row in self.channel.owed_store().load() if row.is_open]
        except Exception:                              # noqa: BLE001 - a summary only
            return ""
        return f"owed: the store holds the table ({len(rows)} open row(s))"

    # -- /state ----------------------------------------------------------------------------
    def describe(self) -> str:
        if not self.enabled:
            return "State store: off (state.backend is not set to telegram)."
        store = self.store
        if store is None:
            return "State store: not started."
        lease = store.lease()
        # #475: no mode in the header -- `state.mode` has one value and nothing runs beside the
        # store any more -- and the running rev, so a deploy can be verified from /state (a bot
        # cannot read its own online notice from its workspace).
        lines = [f"State store ({self.backend}): "
                 + ("ready" if store.ready else "not ready")
                 + (f" -- last error: {self.error}" if self.error else ""),
                 f"rev: {self.running_revision() or 'unknown'}",
                 f"position {store.log.last_pos}, {len(store.keys())} key(s), "
                 f"hash {store.state_hash()}",
                 f"lease: {lease.holder or 'nobody'} (term {lease.term}){self._lease_compare()}",
                 f"snapshot: message {store.snapshot_message or 'none'}"]
        if self._last_divergence:
            # The receipt #477 is verified with: a bot that healed says when and where, so a
            # deploy can be checked from `/state` alone (review).
            when = time.strftime("%H:%M UTC", time.gmtime(self._last_divergence_at))
            lines.append(f"last resync at {when}: {self._last_divergence}")
        lines.extend(self.agreement())
        owed = self._owed_compare()
        if owed:
            lines.append(owed)
        if store.log.rejected:
            lines.append(f"{len(store.log.rejected)} write(s) refused since the snapshot")
        return "\n".join(lines)

    def running_revision(self) -> str:
        """The revision this transport runs -- the same one its online notice carries (#475).

        Read from the channel, which resolves it once at start; a channel without one answers
        "" and ``/state`` says "unknown" rather than inventing a rev.
        """
        return str(getattr(self.channel, "_running_revision", "") or "")

    def _lease_compare(self) -> str:
        """Which lease this is: the store's -- #472 removed the gitbus side."""
        return " -- the coordinator lease"

    def agreement(self) -> list:
        """For each bot's last beat: does this bot's state at that position hash the same?"""
        store = self.store
        if store is None:
            return []
        verdicts = []
        for key in store.keys("probe/"):
            if not key.endswith("/beat"):
                continue
            value = store.read(key) or {}
            who = key.split("/")[1]
            try:
                mine = store.log.hash_at(int(value.get("pos")))
            except (TypeError, ValueError):
                mine = None
            theirs = value.get("hash")
            # "- name verb ...", never "name: ...": an alias opening a line followed by a colon
            # reads as an address, and the transport would @mention every bot (live, 24 Oct).
            if mine is None:
                verdicts.append(f"- {who} last beat before this bot's snapshot (not comparable)")
            else:
                verdicts.append(f"- {who} {'agrees' if mine == theirs else 'DIFFERS'} at "
                                f"p{value.get('pos')} ({theirs})")
        return verdicts
