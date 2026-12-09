"""Photo / image-document handlers: feed the meal buffer.

A photo whose caption tags another person (not the bot) is meant for them, not for the
bot: it is ignored, together with the rest of its album.
"""

from __future__ import annotations

from collections import deque

from aiogram import F, Router
from aiogram.types import Message

from ..chat import BotIdentity, mentions_bot, mentions_someone_else
from ..meal_buffer import MealBuffer, PhotoItem

_SKIPPED_ALBUMS_KEPT = 256


def photo_item_from_message(message: Message) -> PhotoItem | None:
    caption = message.caption
    if message.photo:
        largest = message.photo[-1]
        return PhotoItem(
            file_id=largest.file_id,
            message_id=message.message_id,
            media_type="image/jpeg",
            media_group_id=message.media_group_id,
            caption=caption,
        )
    doc = message.document
    if doc and (doc.mime_type or "").startswith("image/"):
        return PhotoItem(
            file_id=doc.file_id,
            message_id=message.message_id,
            media_type=doc.mime_type or "image/jpeg",
            media_group_id=message.media_group_id,
            caption=caption,
        )
    return None


def addressed_to_someone_else(message: Message, me: BotIdentity) -> bool:
    return mentions_someone_else(message, me) and not mentions_bot(message, me)


def build_router(buffer: MealBuffer, me: BotIdentity) -> Router:
    router = Router(name="photos")
    # Albums whose captioned photo tagged someone else: their other photos are skipped too.
    skipped_albums: deque[str] = deque(maxlen=_SKIPPED_ALBUMS_KEPT)

    @router.message(F.photo | F.document.mime_type.startswith("image/"))
    async def on_photo(message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
            return
        album = message.media_group_id
        if album and album in skipped_albums:
            return
        if addressed_to_someone_else(message, me):
            if album:
                skipped_albums.append(album)
            return
        item = photo_item_from_message(message)
        if item is None:
            return
        buffer.add(
            message.chat.id,
            message.from_user.id,
            item,
            first_name=message.from_user.first_name,
            username=message.from_user.username,
        )

    return router
