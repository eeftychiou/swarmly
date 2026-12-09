"""The desk process: its own Telegram bot, no agent and no model (dashboard v2 §3.3, #577).

Slice 2.2 is the skeleton: connect with the desk's token, clear any webhook that would fight
long polling, and read updates. It does not touch the store yet (2.3) or serve the page (2.4),
so every update is logged and counted, never answered: there is no model here to prompt.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from swarmly.telegram.desk.config import DeskConfig

logger = logging.getLogger(__name__)

#: How long ``desk check`` waits for Telegram before calling it unreachable.
CHECK_TIMEOUT_SECONDS = 20.0


class DeskError(RuntimeError):
    """The desk cannot start as configured (a token that is another bot's, for example)."""


class DeskApp:
    """The long-running desk: a bot that reads updates and serves nothing else yet.

    *bot* and *dispatcher* are injected in tests. With no dispatcher, one is built and the
    message handler registered; with no bot, aiogram's :class:`Bot` is built from the token.
    """

    def __init__(self, config: DeskConfig, *, bot: Any = None, dispatcher: Any = None) -> None:
        self.config = config
        self.bot = bot
        self.dispatcher = dispatcher
        self.me: Any = None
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
        return dispatcher

    # -- lifecycle ---------------------------------------------------------------------
    async def start(self) -> None:
        """Connect and long-poll until stopped. Returns only when polling stops."""
        if self.bot is None:
            self.bot = self._build_bot()
        if self.dispatcher is None:
            self.dispatcher = self._build_dispatcher()
        await self._connect()
        logger.info("desk: polling as %s in %s", self.config.username,
                    self.config.home_channel_id)
        await self.dispatcher.start_polling(self.bot)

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
        """Close the bot session; safe when nothing was started."""
        session = getattr(self.bot, "session", None)
        close = getattr(session, "close", None)
        if close is not None:
            await close()

    # -- updates -----------------------------------------------------------------------
    async def on_message(self, message: Any) -> None:
        """Read one update. The desk answers nothing in 2.2; the store reader is 2.3.

        Only the home channel counts, and only metadata is kept or logged: the desk sees the
        admin's messages and every machine line, and message text has no place in its log.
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
