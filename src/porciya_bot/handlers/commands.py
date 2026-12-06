"""Bot commands."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from typing import Any

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from ..config import Settings
from ..db import repo, stats
from ..db.models import User, utcnow
from ..db.repo import Database
from ..formatting import format_profile, format_today, format_weight
from ..i18n import t
from ..profile import (
    clean_text,
    parse_age,
    parse_height,
    parse_sex,
    parse_weight,
    weight_change,
)


def build_router(settings: Settings, db: Database) -> Router:
    router = Router(name="commands")
    lang = settings.default_language

    def today():
        return utcnow().replace(tzinfo=UTC).astimezone(settings.tz).date()

    async def ensure_user(session, message: Message) -> User:
        u = message.from_user
        assert u is not None
        existing = await repo.get_user(session, u.id)
        if existing is not None and message.chat.type == "private":
            existing.first_name = u.first_name or existing.first_name
            existing.username = u.username
            return existing
        return await repo.upsert_user(
            session,
            user_id=u.id,
            chat_id=message.chat.id,
            first_name=u.first_name,
            username=u.username,
        )

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(t("help.text", lang))

    @router.message(Command("chatid"))
    async def cmd_chatid(message: Message) -> None:
        await message.answer(t("chatid", lang, chat_id=message.chat.id))

    @router.message(Command("today"))
    async def cmd_today(message: Message) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            totals = await stats.daily_totals(session, user.id, today(), settings.tz)
            await session.commit()
        await message.reply(format_today(user.first_name, totals, lang))

    @router.message(Command("forgetme"))
    async def cmd_forgetme(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        if (command.args or "").strip().lower() not in ("yes", "так"):
            await message.reply(t("forgetme.confirm", lang))
            return
        async with db.session() as session:
            deleted = await repo.forget_user(session, message.from_user.id)
            await session.commit()
        await message.reply(t("forgetme.done" if deleted else "forgetme.nothing", lang))

    # --- profile ---------------------------------------------------------------------------

    @router.message(Command("profile"))
    async def cmd_profile(message: Message) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            entries = await repo.weights(session, user.id)
            await session.commit()
        await message.reply(format_profile(user, entries, lang))

    @router.message(Command("age"))
    async def cmd_age(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        age = parse_age(command.args)
        if age is None:
            await message.reply(t("profile.age_usage", lang))
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            user.age = age
            await session.commit()
        await message.reply(t("profile.saved", lang))

    async def set_parsed_field(
        message: Message, command: CommandObject, field: str, parse: Callable[[str], Any]
    ) -> None:
        """A field with a fixed format; "-" clears it, anything unparseable shows usage."""
        if message.from_user is None:
            return
        raw = (command.args or "").strip()
        value = None if raw == "-" else parse(raw)
        if value is None and raw != "-":
            await message.reply(t(f"profile.{field}_usage", lang))
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            setattr(user, field, value)
            await session.commit()
        await message.reply(t("profile.cleared" if value is None else "profile.saved", lang))

    @router.message(Command("height"))
    async def cmd_height(message: Message, command: CommandObject) -> None:
        await set_parsed_field(message, command, "height_cm", parse_height)

    @router.message(Command("sex"))
    async def cmd_sex(message: Message, command: CommandObject) -> None:
        await set_parsed_field(message, command, "sex", parse_sex)

    async def set_text_field(message: Message, command: CommandObject, field: str) -> None:
        if message.from_user is None:
            return
        raw = (command.args or "").strip()
        if not raw:
            await message.reply(t(f"profile.{field}_usage", lang))
            return
        value = None if raw == "-" else clean_text(raw)
        async with db.session() as session:
            user = await ensure_user(session, message)
            setattr(user, field, value)
            await session.commit()
        await message.reply(t("profile.cleared" if value is None else "profile.saved", lang))

    @router.message(Command("activity"))
    async def cmd_activity(message: Message, command: CommandObject) -> None:
        await set_text_field(message, command, "activity")

    @router.message(Command("about"))
    async def cmd_about(message: Message, command: CommandObject) -> None:
        await set_text_field(message, command, "about")

    @router.message(Command("weight"))
    async def cmd_weight(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        kg = parse_weight(command.args)
        if kg is None:
            await message.reply(t("weight.usage", lang))
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            await repo.add_weight(session, user.id, kg)
            entries = await repo.weights(session, user.id)
            await session.commit()
        change = weight_change(entries)
        assert change is not None
        prev_date = (
            entries[-2].recorded_at.replace(tzinfo=UTC).astimezone(settings.tz).date()
            if len(entries) >= 2
            else None
        )
        await message.reply(format_weight(change, prev_date, lang))

    return router
