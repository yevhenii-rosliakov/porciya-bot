"""Text messages addressed to the bot: replies to its messages and @mentions.

Everything else (people talking to each other) is ignored.
"""

from __future__ import annotations

from aiogram import F, Router
from aiogram.types import Message

from ..chat import ChatResponder


def build_router(responder: ChatResponder) -> Router:
    router = Router(name="chat")

    @router.message(F.text & ~F.text.startswith("/"))
    async def on_text(message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        if not responder.addressed_to_me(message):
            return
        await responder.respond(message)

    return router
