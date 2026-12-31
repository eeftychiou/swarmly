"""The desk process: its own Telegram bot, no agent and no model (dashboard v2 §3.3).

The skeleton (2.2) connects with the desk's token and reads updates; 2.3 gives it the store
and pulse view; 2.4 serves the read-only page from that view. Every update is read and
counted; the only answer it sends is its own /status command, and there is no model here to
prompt.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from concurrent.futures import TimeoutError as FuturesTimeout
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional

from swarmly.telegram import localtoken
from swarmly.telegram.authority import Principal
from swarmly.telegram.desk.actions import DeskActions
from swarmly.telegram.desk.config import DeskConfig
from swarmly.telegram.presence import Pulse
from swarmly.telegram.snapshot import Snapshot
from swarmly.telegram.wire import Envelope, MessageType, format_message

logger = logging.getLogger(__name__)

#: How long ``desk check`` waits for Telegram before calling it unreachable.
CHECK_TIMEOUT_SECONDS = 20.0
#: How often the desk says it is alive (design §3.3). Three missed beats -- the workers'
#: :attr:`~swarmly.telegram.channel.AgentChannel.DESK_SILENT_SECONDS` -- trip the fallback.
PULSE_SECONDS = 60.0
#: How long one pulse may take to post before it is given up: a slow Telegram must not hold
#: the desk's start (or a later beat) behind it.
PULSE_TIMEOUT_SECONDS = 15.0
#: How long a page press may take to become a CONTROL note before its answer says so.
ACTION_TIMEOUT_SECONDS = 20.0


class DeskError(RuntimeError):
    """The desk cannot start as configured (a token that is another bot's, for example)."""


class DeskApp:
    """The long-running desk: a bot that reads updates and serves nothing else yet.

    *bot* and *dispatcher* are injected in tests. With no dispatcher, one is built and the
    message handler registered; with no bot, aiogram's :class:`Bot` is built from the token.
    """

    def __init__(self, config: DeskConfig, *, bot: Any = None, dispatcher: Any = None,
                 state: Any = None, serve_page: bool = True) -> None:
        self.config = config
        self.bot = bot
        self.dispatcher = dispatcher
        #: The store/pulse reader (2.3); built on ``start`` unless injected.
        self.state = state
        self.serve_page = serve_page
        #: The read-only page server (2.4), once started.
        self.server: Any = None
        self.me: Any = None
        #: The background pulse task (§3.3), started with the desk and cancelled on stop.
        self._pulse_task: Optional[Any] = None
        #: The desk's page actions (3.1): page request -> its own CONTROL note.
        self.actions: Optional[DeskActions] = None
        #: The event loop the page's presses are carried out on (the server runs in a thread).
        self._loop: Optional[Any] = None
        self.messages_seen = 0
        self.last_seen: Optional[Dict[str, Any]] = None

    # -- construction ------------------------------------------------------------------
    def _build_bot(self) -> Any:
        from aiogram import Bot
        try:
            return Bot(token=self.config.bot_token)
        except Exception as exc:                      # aiogram's token-shape check
            raise DeskError("desk.bot_token is not a Telegram bot token") from exc

    def _build_dispatcher(self) -> Any:
        from aiogram import Dispatcher
        dispatcher = Dispatcher()
        dispatcher.message.register(self.on_message)
        dispatcher.edited_message.register(self.on_edited_message)
        return dispatcher

    # -- lifecycle ---------------------------------------------------------------------
    def _install_api_watch(self) -> Any:
        """Register the #704 request middleware on the desk's bot, once per session."""
        try:
            from swarmly.telegram import api_watch
        except Exception:                          # noqa: BLE001 - no aiogram, no watch
            return None
        watch = getattr(self, "api_watch", None)
        if watch is None:
            alias = str(self.config.name or "").strip().lstrip("@") or "desk"
            watch = api_watch.ApiWatch(alias=alias)
            self.api_watch = watch
        try:
            installed = api_watch.install(self.bot, alias=watch.alias, watch=watch)
            if installed is not None:
                self.api_watch = installed
            return installed
        except Exception:                          # noqa: BLE001 - watching must not stop us
            logger.debug("desk: api watch not registered", exc_info=True)
            return watch

    def api_line(self, now: Optional[float] = None) -> str:
        """The measured Telegram API line for the desk's /status (#704)."""
        watch = getattr(self, "api_watch", None)
        return watch.status_line(now=now) if watch is not None else "api: no calls yet"

    def schedules(self) -> Optional[List[Any]]:
        """The shared admin schedules, read-only (for /status and the page; #990)."""
        state = self.state
        getter = getattr(state, "schedules", None) if state is not None else None
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:                          # noqa: BLE001 - a view, never fatal
            logger.warning("desk: could not read the schedules", exc_info=True)
            return None

    def _api_kind(self, kind: str):
        try:
            from swarmly.telegram import api_watch
            return api_watch.call_kind(kind)
        except Exception:                          # noqa: BLE001 - watching is optional
            return contextlib.nullcontext()

    async def start(self) -> None:
        """Connect and long-poll until stopped. Returns only when polling stops."""
        if self.bot is None:
            self.bot = self._build_bot()
        if self.dispatcher is None:
            self.dispatcher = self._build_dispatcher()
        self._install_api_watch()
        await self._connect()
        try:
            self.ensure_local_token()          # §9: created on first start, mode 0600
        except localtoken.TokenError as exc:
            raise DeskError(f"the local page's token cannot be created: {exc}") from exc
        if self.state is None:
            from swarmly.telegram.desk.state import DeskState
            self.state = DeskState(self.config, bot=self.bot)
        await self.state.start()
        self._loop = asyncio.get_running_loop()
        self.actions = DeskActions(self.config, state=self.state,
                                   send_note=self._post_control_note)
        self._start_page()
        # §3.3: the desk is its own pulse, so the workers can tell it went down. One line
        # before polling starts, then every PULSE_SECONDS; the loop also retries a page port
        # a fallback held, which is how the port comes back to the desk.
        await self.publish_pulse()
        self._pulse_task = asyncio.create_task(self._pulse_loop())
        logger.info("desk: polling as %s in %s", self.config.username,
                    self.config.home_channel_id)
        await self.dispatcher.start_polling(self.bot)

    # -- its own pulse (§3.3) ----------------------------------------------------------
    def desk_pulse(self, *, now: Optional[float] = None) -> Pulse:
        """This desk's heartbeat: who it is, and that it is not an agent."""
        moment = time.time() if now is None else float(now)
        alias = self.config.name.strip().lstrip("@") or "desk"
        status = Snapshot(alias=alias, state="idle", at=moment, every=PULSE_SECONDS,
                          rev="", topic="general").to_dict()
        status["desk"] = True
        getter = getattr(self.state, "spool_acks", None) if self.state is not None else None
        if callable(getter):
            try:
                acks = getter()
            except Exception:                      # noqa: BLE001 - a pulse must go out
                logger.warning("desk: could not read the spool acks", exc_info=True)
                acks = None
            if isinstance(acks, dict):
                status["spool_acks"] = {str(name): str(cursor)
                                        for name, cursor in acks.items()
                                        if isinstance(name, str) and name.strip()
                                        and isinstance(cursor, str) and cursor.strip()
                                        and len(name) <= 128 and len(cursor) <= 64}
        return Pulse(alias=alias, at=moment, role="desk", status=status)

    def pulse_line(self, *, now: Optional[float] = None) -> str:
        """The ``STATUS intent=PULSE`` line a worker reads as the desk's liveness."""
        pulse = self.desk_pulse(now=now)
        return format_message(
            Envelope(type=MessageType.STATUS, to="*", intent="PULSE",
                     ref=f"@{str(self.config.username).lstrip('@')}", rev=""),
            json.dumps(pulse.to_dict(), sort_keys=True, separators=(",", ":")))

    def _pulse_message_path(self) -> Any:
        state_dir = getattr(self.config, "state_dir", None)
        return (state_dir / "pulse-message.json") if state_dir is not None else None

    def _pulse_message(self) -> Optional[tuple[int, Optional[int], int]]:
        """``(chat, topic, message_id)`` of the desk's pulse message, kept across restarts."""
        if "_pulse_message_ref" not in self.__dict__:
            ref: Optional[tuple[int, Optional[int], int]] = None
            path = self._pulse_message_path()
            try:
                if path is not None and path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    topic = data.get("topic")
                    ref = (int(data["chat"]), int(topic) if topic is not None else None,
                           int(data["message"]))
            except Exception:                          # noqa: BLE001 - post a new pulse, then
                logger.warning("desk: unreadable %s; posting a new pulse message", path)
            self._pulse_message_ref = ref
        return self._pulse_message_ref

    def _remember_pulse_message(self, ref: Optional[tuple[int, Optional[int], int]]) -> None:
        self._pulse_message_ref = ref
        path = self._pulse_message_path()
        if path is None:
            return
        try:
            if ref is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"chat": ref[0], "topic": ref[1], "message": ref[2]}),
                                encoding="utf-8")
        except Exception:                              # noqa: BLE001 - kept in memory only
            logger.warning("desk: cannot save %s", path, exc_info=True)

    async def publish_pulse(self, *, now: Optional[float] = None) -> bool:
        """Edit the desk's pulse message in place, or post a new one if none is editable."""
        if self.config.home_channel_id is None or self.bot is None:
            return False
        send = getattr(self.bot, "send_message", None)
        if send is None:
            return False
        chat = int(self.config.home_channel_id)
        raw_topic = self.config.state_topic_id
        if not raw_topic and self.state is not None:
            # The pulse belongs in the swarm's own pulse topic when the desk has learned it;
            # the transport opens it, the desk only reads it.
            with contextlib.suppress(Exception):
                raw_topic = await self.state.channel._ensure_pulse_topic()
        topic: Optional[int] = int(raw_topic) if raw_topic else None
        line = self.pulse_line(now=now)
        ref = self._pulse_message()
        stale: Optional[int] = None
        if ref is not None and (ref[0], ref[1]) != (chat, topic):
            stale = ref[2] if ref[0] == chat else None
            ref = None
        edit = getattr(self.bot, "edit_message_text", None)
        if ref is not None and edit is not None:
            try:
                with self._api_kind("pulse"):
                    await asyncio.wait_for(
                        edit(chat_id=chat, message_id=ref[2], text=line,
                             parse_mode=None, disable_web_page_preview=True),
                        timeout=PULSE_TIMEOUT_SECONDS)
                return True
            except Exception as exc:                   # noqa: BLE001 - replaced below
                if "not modified" in str(exc).lower():
                    return True
                logger.info("desk: pulse message %s cannot be edited (%s); posting anew",
                            ref[2], exc)
        kwargs: Dict[str, Any] = {
            "chat_id": chat,
            "text": line,
            "disable_notification": True,
        }
        if topic is not None:
            kwargs["message_thread_id"] = topic
        try:
            with self._api_kind("pulse"):
                sent = await asyncio.wait_for(send(**kwargs), timeout=PULSE_TIMEOUT_SECONDS)
        except Exception as exc:                   # noqa: BLE001 - a beat must not stop the desk
            logger.warning("desk: the pulse could not be posted: %s", exc)
            return False
        sent_id = sent if isinstance(sent, int) and not isinstance(sent, bool) \
            else getattr(sent, "message_id", None)
        if isinstance(sent_id, int) and not isinstance(sent_id, bool):
            self._remember_pulse_message((chat, topic, int(sent_id)))
            old = ref[2] if ref is not None else stale
            delete = getattr(self.bot, "delete_message", None)
            if old is not None and delete is not None:
                try:
                    with self._api_kind("pulse"):
                        await asyncio.wait_for(
                            delete(chat_id=chat, message_id=old),
                            timeout=PULSE_TIMEOUT_SECONDS)
                except Exception:                      # noqa: BLE001 - best-effort cleanup
                    logger.debug("desk: old pulse message %s not deleted", old, exc_info=True)
        return True

    async def _pulse_loop(self) -> None:
        """Pulse every :data:`PULSE_SECONDS`, and retry a page port a fallback held."""
        while True:
            try:
                await asyncio.sleep(PULSE_SECONDS)
                await self.publish_pulse()
                if self.serve_page and self.server is None:
                    self._start_page()             # the fallback may have released the port
            except asyncio.CancelledError:
                raise
            except Exception:                      # noqa: BLE001 - the loop must survive
                logger.warning("desk: a pulse or the page retry failed", exc_info=True)

    async def _post_control_note(self, line: str) -> None:
        """Post one CONTROL line as the desk: the note is the press's record and its delivery."""
        if self.config.home_channel_id is None or self.bot is None:
            raise DeskError("the desk has no home channel to post a CONTROL note in")
        with self._api_kind("control"):
            await self.bot.send_message(
                chat_id=int(self.config.home_channel_id),
                text=format_message(Envelope(type=MessageType.NOTE, to="*", intent="CONTROL",
                                             ref=f"@{str(self.config.username).lstrip('@')}"),
                                    line),
                disable_notification=True)

    def web_action(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """One press from the page, carried out on the desk's own loop (3.1).

        The HTTP server runs in a thread of its own and the note is an awaitable, so the
        request is handed to the event loop and its answer waited for -- with a bound, like
        the transport's own page (#342).
        """
        loop = self._loop
        if loop is None or loop.is_closed() or self.actions is None:
            return {"ok": False, "refused": "not_running",
                    "text": "the desk is not running its controls"}
        try:
            future = asyncio.run_coroutine_threadsafe(self.actions.act(request), loop)
            return dict(future.result(ACTION_TIMEOUT_SECONDS) or {})
        except FuturesTimeout:
            return {"ok": False, "refused": "timeout",
                    "text": ("the press did not answer in time; it may still have gone out, "
                             "the log will say")}
        except Exception:                          # noqa: BLE001 - a page, not a traceback
            logger.warning("desk: the page action failed", exc_info=True)
            return {"ok": False, "refused": "failed",
                    "text": "the press failed; the log has the reason"}

    def _start_page(self) -> None:
        """Serve the read-only page on the loopback; a busy port is a log line, not a crash."""
        if not self.serve_page:
            return
        from swarmly.telegram import webui
        server = webui.DashboardServer(
            self.web_state, port=int(self.config.web_port or 0),
            public_host=self.config.public_host, title="Swarm desk",
            bot_token=self.config.bot_token, admin_id=self.config.admin_user_id,
            authorize=self.authorize_local,          # §9: the loopback page's own token
            action=self.web_action)                  # 3.1: presses leave as CONTROL notes
        try:
            server.start()
        except OSError as exc:
            logger.warning("desk: the page port %s is not free (%s); not serving",
                           self.config.web_port, exc)
            return
        self.server = server
        logger.info("desk: serving the read-only page at %s (%s)", server.url,
                    f"Mini App for {server.public_host}" if server.requires_init
                    else "loopback")

    def web_state(self) -> Dict[str, Any]:
        """The page's JSON, from the desk's read-only view (2.4)."""
        from swarmly.telegram import webui
        state = self.state
        now = time.time()
        if state is None:
            return {"bots": [], "owed": [], "projects": [], "schedules": None,
                    "registry": {"ready": False, "topics": []}}
        projects = state.projects()
        snaps = state.snapshots(now)
        owed = state.owed()
        inbox = webui.inbox_view(
            now=now, snapshots=snaps, quarantine=state.quarantine_view(), owed=owed,
            home_chat_id=self.config.home_channel_id,
            inbox_topic_id=state.admin_inbox_topic_id(),
        )
        return webui.desk_state(
            now=now, snapshots=snaps, usage=state.usage(),
            roles=state.roles(), lease=state.lease(), owed=owed,
            registry=state.registry(now, projects=projects), projects=projects,
            store=webui.state_view(backend=state.link.backend, mode=state.link.mode,
                                   enabled=True, ready=state.store_ready()),
            controls=(self.actions.controls(now=now) if self.actions is not None else None),
            inbox=inbox, schedules=self.schedules())

    async def _connect(self) -> None:
        """Verify the token and the configured name *before* changing anything on Telegram.

        A wrong token must not delete that bot's webhook: the identity check comes first, and
        an empty desk.name is refused even though there is nothing to compare it with.
        """
        self.me = await self.bot.get_me()
        configured = self.config.name.strip().lstrip("@").lower()
        actual = str(getattr(self.me, "username", "") or "").strip().lower()
        if not configured:
            raise DeskError("desk.name is empty, so the desk cannot verify which bot the "
                            "token belongs to")
        if actual and actual != configured:
            raise DeskError(f"the token belongs to @{actual}, but desk.name is "
                            f"{self.config.username!r}")
        logger.info("desk: connected as @%s (id %s)", actual or "?", getattr(self.me, "id", "?"))
        delete = getattr(self.bot, "delete_webhook", None)
        if delete is not None:
            await delete(drop_pending_updates=False)

    async def stop(self) -> None:
        """Close the page and the bot session; safe when nothing was started."""
        task, self._pulse_task = self._pulse_task, None
        if task is not None:
            with contextlib.suppress(Exception):
                task.cancel()                      # a task from a closed loop cannot be woken
        self._loop = None
        self.actions = None
        if self.server is not None:
            try:
                self.server.stop()
            finally:
                self.server = None
        session = getattr(self.bot, "session", None)
        close = getattr(session, "close", None)
        if close is not None:
            await close()

    # -- the local page's token (§9, 2.5) ------------------------------------------------
    @property
    def local_token_path(self):
        """Where this desk keeps the token: ``<state_dir>/dashboard.token``."""
        return localtoken.token_path(self.config.state_dir)

    def ensure_local_token(self) -> str:
        """Create (mode 0600) or read the token the local page sends back."""
        return localtoken.ensure_token(self.local_token_path)

    def authorize_local(self, *, peer: str, host: str, origin: str = "",
                        authorization: str = "", write: bool = False
                        ) -> tuple[Optional[Principal], str]:
        """``(principal, why not)`` for one request from the loopback page.

        The token is read on every call, so ``desk token --rotate`` takes effect in the
        running desk without a restart (the file is the source of truth, not a cached value).
        """
        try:
            token = localtoken.read_token(self.local_token_path)
        except localtoken.TokenError as exc:
            return None, f"the local token cannot be read: {exc}"
        return localtoken.authorize(
            token=token, peer=peer, host=host,
            origin=origin, authorization=authorization, write=write)

    # -- updates -----------------------------------------------------------------------
    async def on_message(self, message: Any) -> None:
        """Read one update, count it, and answer the desk's own /status command.

        Only the home channel counts, and only metadata is kept or logged: the desk sees the
        admin's messages and every machine line, and message text has no place in its log.
        There is no model turn here; when named with /status (or /diag, /where) it replies
        from its own state and the measured API line.
        """
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        if self.config.home_channel_id is not None \
                and chat_id != self.config.home_channel_id:
            logger.debug("desk: ignoring update from chat %s (not the home channel)", chat_id)
            return
        text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
        sender = getattr(message, "from_user", None)
        self.messages_seen += 1
        self.last_seen = {
            "chat_id": chat_id,
            "message_id": getattr(message, "message_id", None),
            "from_id": getattr(sender, "id", None),
            "text_length": len(str(text)),
        }
        logger.info("desk: update chat=%s message=%s from=%s chars=%d",
                    self.last_seen["chat_id"], self.last_seen["message_id"],
                    self.last_seen["from_id"], self.last_seen["text_length"])
        if self.state is not None:
            try:
                self.state.on_message(_event_from(message))
            except Exception:                      # noqa: BLE001 - one update, not the desk
                logger.warning("desk: could not read update %s",
                               self.last_seen.get("message_id"), exc_info=True)
        from swarmly.telegram.commands import parse_command, status_reply
        parsed = parse_command(text)
        if parsed and parsed[0] in ("status", "diag", "where"):
            target = parsed[1]
            if target and target.lstrip("@").lower() == str(
                    self.config.username).lstrip("@").lower():
                alias = str(self.config.name or "").strip().lstrip("@") or "desk"
                from swarmly.telegram import schedule_runner
                result = (f"{self.api_line()} "
                          f"schedules={schedule_runner.status_text(self.schedules())}")
                from swarmly.telegram.speaker import decorate as speaker_decorate
                kwargs: Dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": speaker_decorate(
                        status_reply(alias, task="desk", result=result),
                        severity="info", handler="the admin")}
                if getattr(message, "message_id", None) is not None:
                    kwargs["reply_to_message_id"] = message.message_id
                if getattr(message, "message_thread_id", None) is not None:
                    kwargs["message_thread_id"] = message.message_thread_id
                try:
                    with self._api_kind("reply"):
                        await self.bot.send_message(**kwargs)
                except Exception as exc:           # noqa: BLE001 - one answer, not the poller
                    logger.warning("desk: could not answer /status: %s", exc)

    async def on_edited_message(self, message: Any) -> None:
        """Read an edited message for a worker's pulse only; never answer commands (#964)."""
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        if self.config.home_channel_id is not None \
                and chat_id != self.config.home_channel_id:
            return
        if self.state is not None:
            try:
                self.state.on_edited_message(_event_from(message))
            except Exception:                      # noqa: BLE001 - one edit, not the desk
                logger.warning("desk: could not read edited update %s",
                               getattr(message, "message_id", None), exc_info=True)


async def check_telegram(config: DeskConfig, problems: List[str], notes: List[str]) -> str:
    """Ask Telegram what only it knows: the token works, it is this bot, and the desk is in
    the group with the access it needs. An unreachable Telegram is a note, not a problem.

    The desk needs the group as a member; privacy off matters because the page's data comes
    from machine lines every bot posts. Returns a one-line status for ``desk check``.
    """
    if not config.token_is_present() or not config.home_channel_id:
        return "skipped (no token or home_channel_id yet)"
    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, \
        TelegramUnauthorizedError
    try:
        bot = Bot(token=config.bot_token)
    except Exception as exc:                      # aiogram's token-shape check
        problems.append(f"desk.bot_token is not a Telegram bot token ({exc}): a token is "
                        "'<digits>:<secret>' from @BotFather")
        return "token invalid"
    try:
        try:
            me = await asyncio.wait_for(bot.get_me(), CHECK_TIMEOUT_SECONDS)
        except TelegramUnauthorizedError:
            problems.append("Telegram rejects the desk bot token (getMe: Unauthorized)")
            return "token rejected"
        except Exception as exc:                      # noqa: BLE001 - unreachable is a note
            notes.append(f"could not ask Telegram: {exc}")
            return "not reachable"
        actual = str(getattr(me, "username", "") or "").strip()
        if actual and actual.lower() != config.name.strip().lstrip("@").lower():
            problems.append(f"the token belongs to @{actual}, but desk.name is "
                            f"{config.username!r}")
        try:
            member = await asyncio.wait_for(
                bot.get_chat_member(config.home_channel_id, me.id), CHECK_TIMEOUT_SECONDS)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            problems.append(f"@{actual} is not in the home channel {config.home_channel_id} "
                            f"({exc.message}): add the desk bot to the group")
            return f"@{actual}: NOT IN THE GROUP"
        except Exception as exc:                      # noqa: BLE001 - unreachable is a note
            notes.append(f"could not ask Telegram about the group: {exc}")
            return f"@{actual}: membership not checked"
        status = str(getattr(member.status, "value", member.status))
        if status in ("left", "kicked"):
            problems.append(f"@{actual} has {status} the home channel: add the desk bot back")
        elif status not in ("administrator", "creator") \
                and not getattr(me, "can_read_all_group_messages", False):
            problems.append(f"@{actual} is a plain member with Group Privacy on, so the desk "
                            "would not see the group's machine lines: make it an admin, or "
                            "disable privacy in @BotFather")
        # The workers recognise the desk's CONTROL notes by this id (desk.user_id, §4).
        notes.append(f"desk.user_id for each worker's config: {getattr(me, 'id', '?')}")
        return f"@{actual}: {status}"
    finally:
        session = getattr(bot, "session", None)
        close = getattr(session, "close", None)
        if close is not None:
            await close()


def _event_from(message: Any) -> Any:
    """The fields :class:`DeskState` reads, from an aiogram message (no agent, no routing)."""
    from swarmly.telegram.topics import name_from_message
    author = getattr(message, "from_user", None)
    chat = getattr(message, "chat", None)
    topic_name, _current = name_from_message(message)
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    return SimpleNamespace(
        text=str(text),
        chat_id=getattr(chat, "id", None),
        author_id=getattr(author, "id", None),
        author_username=getattr(author, "username", None),
        author_is_bot=bool(getattr(author, "is_bot", False)),
        message_id=getattr(message, "message_id", None),
        thread_id=(getattr(message, "message_thread_id", None)
                   if getattr(message, "is_topic_message", False) else None),
        topic_name=topic_name,
        raw=message,
        real_ingress=True,
    )
