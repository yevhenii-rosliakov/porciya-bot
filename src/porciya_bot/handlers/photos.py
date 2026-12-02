"""Photo / image-document handlers: feed the meal buffer."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.types import Message

from ..meal_buffer import MealBuffer, PhotoItem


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


def build_router(buffer: MealBuffer) -> Router:
    router = Router(name="photos")

    @router.message(F.photo | F.document.mime_type.startswith("image/"))
    async def on_photo(message: Message) -> None:
        if message.from_user is None or message.from_user.is_bot:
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
