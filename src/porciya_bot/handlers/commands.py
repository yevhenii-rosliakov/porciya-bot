"""Bot commands."""

from __future__ import annotations

from datetime import UTC

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from ..config import Settings
from ..db import repo, stats
from ..db.models import User, utcnow
from ..db.repo import Database
from ..formatting import format_stats, format_today, format_top
from ..i18n import t
from ..meal_buffer import BufferedMeal
from ..pipeline import MealPipeline
from .photos import photo_item_from_message

GOAL_MIN, GOAL_MAX = 800, 10000
ROAST_LEVELS = ("off", "soft", "spicy")
PERIODS = ("week", "month")


def build_router(settings: Settings, db: Database, pipeline: MealPipeline) -> Router:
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
            roast_default=settings.roast_default,
        )

    def period_arg(command: CommandObject) -> str:
        arg = (command.args or "").strip().lower()
        return arg if arg in PERIODS else "week"

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(t("help.text", lang))

    @router.message(Command("chatid"))
    async def cmd_chatid(message: Message) -> None:
        await message.answer(t("chatid", lang, chat_id=message.chat.id))

    @router.message(Command("goal"))
    async def cmd_goal(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        arg = (command.args or "").strip().lower()
        if not arg:
            await message.reply(t("goal.usage", lang))
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            if arg in ("off", "0", "none"):
                user.daily_kcal_goal = None
                text = t("goal.cleared", lang)
            else:
                try:
                    goal = int(arg.replace(" ", ""))
                except ValueError:
                    goal = -1
                if not GOAL_MIN <= goal <= GOAL_MAX:
                    await message.reply(t("goal.invalid", lang, min=GOAL_MIN, max=GOAL_MAX))
                    return
                user.daily_kcal_goal = goal
                text = t("goal.set", lang, goal=goal)
            await session.commit()
        await message.reply(text)

    @router.message(Command("roast"))
    async def cmd_roast(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        arg = (command.args or "").strip().lower()
        async with db.session() as session:
            user = await ensure_user(session, message)
            if arg not in ROAST_LEVELS:
                level = user.roast_level
                await session.commit()
                await message.reply(t("roast.usage", lang, level=level))
                return
            user.roast_level = arg
            await session.commit()
        await message.reply(t(f"roast.set.{arg}", lang))

    @router.message(Command("today"))
    async def cmd_today(message: Message) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            totals = await stats.daily_totals(session, user.id, today(), settings.tz)
            await session.commit()
        await message.reply(format_today(user.first_name, totals, user.daily_kcal_goal, lang))

    @router.message(Command("stats"))
    async def cmd_stats(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            s = await stats.user_stats(session, user, today(), period_arg(command), settings.tz)
            await session.commit()
        await message.reply(format_stats(user.first_name, s, lang))

    @router.message(Command("top"))
    async def cmd_top(message: Message, command: CommandObject) -> None:
        async with db.session() as session:
            boards = await stats.leaderboards(
                session, message.chat.id, today(), period_arg(command), settings.tz
            )
        await message.reply(format_top(boards, lang))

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

    @router.message(Command("review"))
    async def cmd_review(message: Message) -> None:
        target = message.reply_to_message
        item = photo_item_from_message(target) if target else None
        if target is None or item is None or target.from_user is None:
            await message.reply(t("review.usage", lang))
            return
        async with db.session() as session:
            existing = await repo.find_meal_by_message(session, message.chat.id, target.message_id)
        meal = BufferedMeal(
            chat_id=message.chat.id,
            user_id=target.from_user.id,
            first_name=target.from_user.first_name,
            username=target.from_user.username,
            items=[item],
            first_at=0.0,
        )
        await pipeline.process(
            meal,
            replace_meal_id=existing.id if existing else None,
            eaten_at=existing.eaten_at if existing else None,
        )

    return router
