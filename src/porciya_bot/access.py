"""Chat allowlist."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject

from .config import Settings

log = logging.getLogger(__name__)

GROUP_TYPES = {"group", "supergroup"}
# Commands answered in any chat, so admins can discover the chat id before allowlisting it.
ALWAYS_ALLOWED_COMMANDS = {"/chatid"}
ADMIN_COMMAND = "/admin"


def is_chat_allowed(chat_type: str, chat_id: int, settings: Settings) -> bool:
    if chat_type == "private":
        return settings.allow_private
    if chat_type in GROUP_TYPES:
        return chat_id in settings.allowed_chat_ids
    return False


def _is_admin_request(message: Message, settings: Settings) -> bool:
    """/admin works for admins in a private chat, whether or not others may write there."""
    return (
        message.chat.type == "private"
        and message.from_user is not None
        and message.from_user.id in settings.admin_user_ids
        and _command(message.text) == ADMIN_COMMAND
    )


def _command(text: str | None) -> str | None:
    if not text or not text.startswith("/"):
        return None
    return text.split()[0].split("@")[0].lower()


class AllowlistMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._reported: set[int] = set()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            if _command(event.text) in ALWAYS_ALLOWED_COMMANDS:
                return await handler(event, data)
            if _is_admin_request(event, self.settings):
                return await handler(event, data)
            if not is_chat_allowed(event.chat.type, event.chat.id, self.settings):
                if event.chat.id not in self._reported:
                    # Logged once per chat: makes a wrong ALLOWED_CHAT_IDS easy to spot.
                    self._reported.add(event.chat.id)
                    log.info(
                        "ignoring message from chat not in ALLOWED_CHAT_IDS",
                        extra={"chat_id": event.chat.id, "chat_type": event.chat.type},
                    )
                return None
        return await handler(event, data)
