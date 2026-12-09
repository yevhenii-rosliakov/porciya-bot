from __future__ import annotations

from datetime import datetime

from aiogram.types import Chat, Message, MessageEntity, PhotoSize, User

from porciya_bot.chat import BotIdentity
from porciya_bot.handlers.photos import addressed_to_someone_else, build_router

ME = BotIdentity(id=999, username="PorciyaBot")
CHAT = Chat(id=-100, type="supergroup")
OLYA = User(id=7, is_bot=False, first_name="Оля")
PETRO = User(id=8, is_bot=False, first_name="Петро")


def photo_msg(
    caption: str | None = None,
    *,
    mid: int = 1,
    album: str | None = None,
    entities: list[MessageEntity] | None = None,
) -> Message:
    if caption and entities is None and "@" in caption:
        start = caption.index("@")
        end = start + len(caption[start:].split()[0])
        entities = [MessageEntity(type="mention", offset=start, length=end - start)]
    return Message(
        message_id=mid,
        date=datetime(2026, 12, 3, 12, 0),
        chat=CHAT,
        from_user=OLYA,
        photo=[PhotoSize(file_id=f"f{mid}", file_unique_id=f"u{mid}", width=10, height=10)],
        caption=caption,
        caption_entities=entities,
        media_group_id=album,
    )


class RecordingBuffer:
    def __init__(self) -> None:
        self.added: list[int] = []

    def add(self, chat_id, user_id, item, **_) -> None:
        self.added.append(item.message_id)


def test_who_the_photo_is_addressed_to() -> None:
    assert addressed_to_someone_else(photo_msg("@petro дивись"), ME)
    by_name = [MessageEntity(type="text_mention", offset=0, length=5, user=PETRO)]
    assert addressed_to_someone_else(photo_msg("Петро глянь", entities=by_name), ME)
    assert not addressed_to_someone_else(photo_msg("@PorciyaBot оціни"), ME)
    assert not addressed_to_someone_else(photo_msg("обід"), ME)
    assert not addressed_to_someone_else(photo_msg(), ME)
    both = photo_msg(
        "@petro @PorciyaBot",
        entities=[
            MessageEntity(type="mention", offset=0, length=6),
            MessageEntity(type="mention", offset=7, length=11),
        ],
    )
    assert not addressed_to_someone_else(both, ME)


async def test_photo_tagging_someone_else_is_ignored_with_its_album() -> None:
    buffer = RecordingBuffer()
    on_photo = build_router(buffer, ME).message.handlers[0].callback  # type: ignore[arg-type]
    await on_photo(photo_msg("@petro це тобі", mid=1, album="a"))
    await on_photo(photo_msg(mid=2, album="a"))
    await on_photo(photo_msg("@petro мем", mid=3))
    await on_photo(photo_msg("обід", mid=4))
    await on_photo(photo_msg(mid=5, album="b"))
    assert buffer.added == [4, 5]
