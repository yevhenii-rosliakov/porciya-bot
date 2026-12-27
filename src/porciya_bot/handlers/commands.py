"""Bot commands."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from .. import i18n
from ..analyzer import Analyzer
from ..backdate import split_backdate
from ..clock import DayClock
from ..config import Settings
from ..db import repo, stats
from ..db.models import DailySummary, Meal, User, utcnow
from ..db.repo import Database
from ..formatting import (
    esc,
    fmt_kg,
    format_profile,
    format_today,
    format_top,
    format_week,
    format_weight,
)
from ..i18n import t
from ..leaderboard import leaderboard
from ..maintenance import day_targets
from ..meal_buffer import BufferedMeal
from ..pipeline import MealPipeline
from ..profile import (
    Targets,
    age_too_young,
    bmr_kcal,
    clean_text,
    parse_age,
    parse_height,
    parse_sex,
    parse_timezone,
    parse_weight,
    weight_change,
    weight_trend,
)
from ..profile_factors import refresh_factors

MAX_MEAL_TEXT = 1000


def build_router(
    settings: Settings, db: Database, pipeline: MealPipeline, analyzer: Analyzer
) -> Router:
    router = Router(name="commands")

    def clock_of(user: User) -> DayClock:
        return settings.clock_for(user.timezone)

    def today_of(user: User) -> date:
        return clock_of(user).day_of(utcnow())

    def lang_of(user: User | None) -> str:
        return (user.language if user else None) or settings.default_language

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

    async def load_targets(
        session, user: User, entries: list, burned_today: int = 0
    ) -> Targets | None:
        return await day_targets(
            session,
            user,
            entries,
            today_of(user),
            clock_of(user),
            burned_today,
            eatback=settings.workout_eatback,
        )

    async def lang_for(message: Message) -> str:
        if message.from_user is None:
            return settings.default_language
        return await pipeline.user_language(message.from_user.id)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(t("help.text", await lang_for(message)))

    @router.message(Command("chatid"))
    async def cmd_chatid(message: Message) -> None:
        await message.answer(t("chatid", await lang_for(message), chat_id=message.chat.id))

    @router.message(Command("today"))
    async def cmd_today(message: Message) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            totals = await stats.daily_totals(session, user.id, today_of(user), clock_of(user))
            entries = await repo.weights(session, user.id)
            target = await load_targets(session, user, entries, totals.burned_kcal)
            await session.commit()
        await message.reply(format_today(user.first_name, totals, lang_of(user), target))

    @router.message(Command("week"))
    async def cmd_week(message: Message) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            entries = await repo.weights(session, user.id)
            bmr = bmr_kcal(user, entries[-1].kg if entries else None)
            week = await stats.week_stats(session, user.id, today_of(user), clock_of(user), bmr=bmr)
            # The target without workouts: the week's burned kcal are shown on their own line.
            target = await load_targets(session, user, entries)
            await session.commit()
        await message.reply(
            format_week(user.first_name, week, lang_of(user), target, weight_trend(entries))
        )

    @router.message(Command("top"))
    async def cmd_top(message: Message) -> None:
        async with db.session() as session:
            standings = await leaderboard(session, message.chat.id, utcnow(), settings)
        await message.reply(format_top(standings, await lang_for(message)))

    @router.message(Command("remind"))
    async def cmd_remind(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        lang = await lang_for(message)
        choice = (command.args or "").strip().lower()
        if choice not in ("on", "off"):
            await message.reply(t("remind.usage", lang))
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            user.reminders = choice == "on"
            await session.commit()
        await message.reply(t("remind.on" if choice == "on" else "remind.off", lang))

    @router.message(Command("forgetme"))
    async def cmd_forgetme(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        lang = await lang_for(message)
        if (command.args or "").strip().lower() not in ("yes", "так"):
            await message.reply(t("forgetme.confirm", lang))
            return
        async with db.session() as session:
            deleted = await repo.forget_user(session, message.from_user.id)
            await session.commit()
        await message.reply(t("forgetme.done" if deleted else "forgetme.nothing", lang))

    # --- logging food without a photo, undoing an entry ---------------------------------

    @router.message(Command("eat"))
    async def cmd_eat(message: Message, command: CommandObject) -> None:
        u = message.from_user
        if u is None:
            return
        text = (command.args or "").strip()
        if not split_backdate([text])[1]:  # nothing, or just "yesterday"
            await message.reply(t("eat.usage", await lang_for(message)))
            return
        await pipeline.process(
            BufferedMeal.from_text(
                chat_id=message.chat.id,
                user_id=u.id,
                first_name=u.first_name or "",
                username=u.username,
                text=text[:MAX_MEAL_TEXT],
                message_id=message.message_id,
            )
        )

    @router.message(Command("undo"))
    async def cmd_undo(message: Message) -> None:
        u = message.from_user
        if u is None:
            return
        chat_id = message.chat.id
        lang = await lang_for(message)
        target = message.reply_to_message
        async with db.session() as session:
            if target is not None:
                entry = await repo.entry_for_message(session, chat_id, target.message_id)
                if entry is not None and entry.user_id != u.id:
                    await message.reply(t("undo.not_yours", lang))
                    return
            else:
                since = utcnow() - timedelta(hours=settings.undo_window_hours)
                entry = await repo.latest_entry(session, u.id, chat_id, since)
            if entry is None:
                await message.reply(t("undo.nothing", lang))
                return
            if isinstance(entry, Meal):
                text = t("undo.meal", lang, dish=esc(entry.dish), kcal=entry.kcal)
                await repo.delete_meal(session, entry.id)
            elif isinstance(entry, DailySummary):
                day = entry.date.strftime("%d.%m")
                text = t("undo.summary", lang, date=day, kcal=entry.kcal)
                await repo.delete_daily_summary(session, entry.user_id, entry.date)
            else:
                text = t("undo.activity", lang, what=esc(entry.description), kcal=entry.kcal_burned)
                await repo.delete_activity(session, entry.id)
            await session.commit()
        await message.reply(text)

    # --- profile ---------------------------------------------------------------------------

    @router.message(Command("profile"))
    async def cmd_profile(message: Message) -> None:
        if message.from_user is None:
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            entries = await repo.weights(session, user.id)
            target = await load_targets(session, user, entries)
            await session.commit()
        await message.reply(
            format_profile(user, entries, lang_of(user), target, weight_trend(entries))
        )

    @router.message(Command("lang"))
    async def cmd_lang(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        code = (command.args or "").strip().lower()
        available = i18n.available_languages()
        if code not in available:
            await message.reply(
                t("lang.usage", await lang_for(message), languages=", ".join(available))
            )
            return
        async with db.session() as session:
            user = await ensure_user(session, message)
            user.language = code
            await session.commit()
        await message.reply(t("lang.saved", code))

    @router.message(Command("age"))
    async def cmd_age(message: Message, command: CommandObject) -> None:
        if message.from_user is None:
            return
        if age_too_young(command.args):
            # A real age under 18 gets its own answer: the usage hint would read as "you
            # typed it wrong".
            await message.reply(t("profile.age_adult_only", await lang_for(message)))
            return
        await set_parsed_field(message, command, "age", parse_age)

    async def set_parsed_field(
        message: Message, command: CommandObject, field: str, parse: Callable[[str], Any]
    ) -> None:
        """A field with a fixed format; "-" clears it, anything unparseable shows usage."""
        if message.from_user is None:
            return
        lang = await lang_for(message)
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

    @router.message(Command("tz"))
    async def cmd_tz(message: Message, command: CommandObject) -> None:
        await set_parsed_field(message, command, "timezone", parse_timezone)

    async def set_text_field(message: Message, command: CommandObject, field: str) -> None:
        """Free text that also feeds the daily target (activity factors, weight goal)."""
        if message.from_user is None:
            return
        lang = await lang_for(message)
        raw = (command.args or "").strip()
        if not raw:
            await message.reply(t(f"profile.{field}_usage", lang))
            return
        value = None if raw == "-" else clean_text(raw)
        async with db.session() as session:
            user = await ensure_user(session, message)
            setattr(user, field, value)
            # Saved first: an open write would lock the DB for as long as Claude takes, also
            # for storing that call's own usage.
            await session.commit()
            await refresh_factors(user, analyzer)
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
        lang = await lang_for(message)
        if (command.args or "").strip() == "-":
            await delete_latest_weight(message, lang)
            return
        kg = parse_weight(command.args)
        if kg is None:
            await message.reply(t("weight.usage", lang))
            return
        now = utcnow()
        async with db.session() as session:
            user = await ensure_user(session, message)
            # One weigh-in a day: a second one is a typo being fixed.
            clock = clock_of(user)
            start, end = clock.bounds(clock.day_of(now))
            same_day = [
                e for e in await repo.weights(session, user.id) if start <= e.recorded_at < end
            ]
            for entry in same_day:
                await repo.delete_weight(session, entry)
            await repo.add_weight(session, user.id, kg, recorded_at=now)
            entries = await repo.weights(session, user.id)
            await session.commit()
        replaced_kg = same_day[-1].kg if same_day else None
        change = weight_change(entries)
        assert change is not None
        prev_date = clock.day_of(entries[-2].recorded_at) if len(entries) >= 2 else None
        await message.reply(
            format_weight(change, prev_date, lang, weight_trend(entries), replaced_kg)
        )

    async def delete_latest_weight(message: Message, lang: str) -> None:
        async with db.session() as session:
            user = await ensure_user(session, message)
            entries = await repo.weights(session, user.id)
            if entries:
                await repo.delete_weight(session, entries[-1])
            await session.commit()
        if not entries:
            await message.reply(t("weight.nothing", lang))
            return
        day = clock_of(user).day_of(entries[-1].recorded_at).strftime("%d.%m")
        await message.reply(t("weight.deleted", lang, kg=fmt_kg(entries[-1].kg), date=day))

    return router
