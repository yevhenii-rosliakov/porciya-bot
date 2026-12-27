"""Answer text messages addressed to the bot: replies to its messages and @mentions."""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Awaitable
from dataclasses import dataclass

from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message
from aiogram.types import User as TelegramUser

from .analyzer import (
    ActivityCorrection,
    Analyzer,
    AnalyzerError,
    ChatContext,
    MealCorrection,
)
from .config import Settings
from .db import repo, stats
from .db.models import Activity, Meal, utcnow
from .db.repo import Database
from .i18n import t
from .maintenance import observed_maintenance
from .pipeline import MealPipeline
from .profile import profile_payload
from .ratelimit import Quota
from .usage import attributed_to

log = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 2000


@dataclass(frozen=True)
class BotIdentity:
    id: int
    username: str


def _text_of(message: Message) -> str:
    return message.text or message.caption or ""


def mentions_bot(message: Message, me: BotIdentity) -> bool:
    text = _text_of(message)
    for ent in message.entities or message.caption_entities or []:
        if ent.type == "mention":
            if ent.extract_from(text).lstrip("@").lower() == me.username.lower():
                return True
        elif ent.type == "text_mention" and ent.user is not None and ent.user.id == me.id:
            return True
    return False


def mentions_someone_else(message: Message, me: BotIdentity) -> bool:
    """The message tags a person other than the bot (@username or a name link)."""
    text = _text_of(message)
    for ent in message.entities or message.caption_entities or []:
        if ent.type == "mention":
            if ent.extract_from(text).lstrip("@").lower() != me.username.lower():
                return True
        elif ent.type == "text_mention" and ent.user is not None and ent.user.id != me.id:
            return True
    return False


def is_reply_to_bot(message: Message, me: BotIdentity) -> bool:
    target = message.reply_to_message
    return bool(target and target.from_user and target.from_user.id == me.id)


def strip_mention(text: str, me: BotIdentity) -> str:
    return re.sub(rf"@{re.escape(me.username)}\b", "", text, flags=re.IGNORECASE).strip()


class ChatResponder:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        analyzer: Analyzer,
        settings: Settings,
        quota: Quota,
        pipeline: MealPipeline,
        me: BotIdentity,
    ) -> None:
        self.bot = bot
        self.db = db
        self.analyzer = analyzer
        self.settings = settings
        self.quota = quota
        self.pipeline = pipeline
        self.me = me

    def addressed_to_me(self, message: Message) -> bool:
        # In a private chat everything is said to the bot; in groups only replies and mentions.
        if message.chat.type == "private":
            return True
        return is_reply_to_bot(message, self.me) or mentions_bot(message, self.me)

    async def respond(self, message: Message) -> None:
        u = message.from_user
        if u is None or u.is_bot:
            return
        with attributed_to(u.id, message.chat.id, u.first_name, u.username):
            await self._respond(message, u)

    async def _respond(self, message: Message, u: TelegramUser) -> None:
        s = self.settings
        chat_id = message.chat.id
        lang = await self.pipeline.user_language(u.id)

        refused = await self.pipeline.limit_reply(
            await self.quota.take(u.id, chat_id, "chat"), "chat", lang
        )
        if refused:
            await self.pipeline.send_html(chat_id, refused, reply_to=message.message_id)
            return

        with contextlib.suppress(TelegramAPIError):
            await self.bot.send_chat_action(chat_id, ChatAction.TYPING)

        target = message.reply_to_message
        bot_message = quoted = quoted_author = ""
        if target is not None:
            if target.from_user and target.from_user.id == self.me.id:
                bot_message = _text_of(target)
            elif target.from_user and not target.from_user.is_bot:
                quoted = _text_of(target)
                quoted_author = target.from_user.first_name or ""

        now = utcnow()
        own_entry: Meal | Activity | None = None
        async with self.db.session() as session:
            user = await repo.get_user(session, u.id)
            clock = s.clock_for(user.timezone if user else None)
            now_local, today = clock.local(now), clock.day_of(now)
            totals = await stats.daily_totals(session, u.id, today, clock)
            start, end = clock.bounds(today)
            meals = await repo.meals_between(session, start, end, user_id=u.id)
            workouts = await repo.activities_between(session, start, end, user_id=u.id)
            entries = await repo.weights(session, u.id)
            profile = profile_payload(
                user,
                entries,
                burned_today=totals.burned_kcal,
                eatback=s.workout_eatback,
                observed_maintenance=await observed_maintenance(
                    session, user, entries, today, clock, s.workout_eatback
                ),
            )
            if bot_message and target is not None:
                entry = await repo.entry_for_message(session, chat_id, target.message_id)
                # Only the person who ate it (or trained) can correct it.
                if isinstance(entry, Meal | Activity) and entry.user_id == u.id:
                    own_entry = entry

        ctx = ChatContext(
            language=t("language_name", lang),
            first_name=u.first_name or "",
            local_time=now_local.strftime("%Y-%m-%d %H:%M (%A)"),
            text=strip_mention(_text_of(message), self.me)[:MAX_MESSAGE_CHARS],
            bot_message=bot_message[:MAX_MESSAGE_CHARS],
            quoted_message=quoted[:MAX_MESSAGE_CHARS],
            quoted_author=quoted_author,
            today_total={
                "kcal": totals.kcal,
                "protein_g": totals.protein_g,
                "fat_g": totals.fat_g,
                "carbs_g": totals.carbs_g,
                "fiber_g": totals.fiber_g,
                "alcohol_g": totals.alcohol_g,
                "meals_logged": totals.meals,
                "burned_kcal": totals.burned_kcal,
                "from_daily_summary_screenshot": totals.source == "summary",
            },
            today_meals=[
                {
                    "time": clock.local(m.eaten_at).strftime("%H:%M"),
                    "dish": m.dish,
                    "kcal": m.kcal,
                    "protein_g": m.protein_g,
                    "meal_type": m.meal_type or "main",
                    "health_score": m.health_score,
                }
                for m in meals
            ],
            today_workouts=[
                {
                    "time": clock.local(a.done_at).strftime("%H:%M"),
                    "description": a.description,
                    "minutes": a.minutes,
                    "kcal_burned": a.kcal_burned,
                }
                for a in workouts
            ],
            profile=profile,
        )
        if isinstance(own_entry, Meal):
            await self._answer_about_meal(message, ctx, own_entry, lang)
            return
        if isinstance(own_entry, Activity):
            await self._answer_about_workout(message, ctx, own_entry, lang)
            return
        try:
            reply = await self.analyzer.chat(ctx)
        except AnalyzerError as e:
            log.error("chat failed", extra={"chat_id": chat_id, "err": str(e)})
            await self.pipeline.send_html(
                chat_id, t("errors.chat_api", lang), reply_to=message.message_id
            )
            return
        await self.pipeline.send_html(
            chat_id, reply or t("errors.chat_unparsed", lang), reply_to=message.message_id
        )
        log.info("chat reply sent", extra={"chat_id": chat_id, "reply": bool(bot_message)})

    async def _answer_about_meal(
        self, message: Message, ctx: ChatContext, meal: Meal, lang: str
    ) -> None:
        """A reply under the person's own meal review: correct the meal if they give
        facts ("half a portion", "450 kcal"), otherwise just answer."""
        chat_id = message.chat.id
        stored = {
            "dish": meal.dish,
            "kcal": meal.kcal,
            "protein_g": meal.protein_g,
            "fat_g": meal.fat_g,
            "carbs_g": meal.carbs_g,
            "alcohol_g": meal.alcohol_g,
            "fiber_g": meal.fiber_g,
            "meal_type": meal.meal_type or "main",
            "macros_source": meal.macros_source,
            "estimated_kcal_from_photo": meal.estimated_kcal,
            "health_score": meal.health_score,
        }
        answer = await self._ask(self.analyzer.correct(ctx, stored), message, lang)
        if answer is None:
            return
        text = answer.reply_text
        if answer.is_correction:
            await self._apply(meal.id, answer)
            text += "\n\n" + t(
                "corrected_line",
                lang,
                old=meal.kcal,
                kcal=answer.kcal,
                protein=answer.protein_g,
                fat=answer.fat_g,
                carbs=answer.carbs_g,
            )
            if answer.alcohol_g:
                text += "\n" + t("alcohol_line", lang, alcohol=answer.alcohol_g)
        await self.pipeline.send_html(chat_id, text, reply_to=message.message_id)
        log.info(
            "meal reply answered",
            extra={"chat_id": chat_id, "corrected": answer.is_correction},
        )

    async def _ask[A](self, call: Awaitable[A | None], message: Message, lang: str) -> A | None:
        """The model's answer; without a usable one the person is told and it's None."""
        chat_id = message.chat.id
        try:
            answer = await call
        except AnalyzerError as e:
            log.error("correction failed", extra={"chat_id": chat_id, "err": str(e)})
            await self.pipeline.send_html(
                chat_id, t("errors.chat_api", lang), reply_to=message.message_id
            )
            return None
        if answer is None:
            await self.pipeline.send_html(
                chat_id, t("errors.chat_unparsed", lang), reply_to=message.message_id
            )
        return answer

    async def _answer_about_workout(
        self, message: Message, ctx: ChatContext, workout: Activity, lang: str
    ) -> None:
        """The same under the person's own workout ("it was 40 minutes", "burned 300")."""
        chat_id = message.chat.id
        stored = {
            "description": workout.description,
            "minutes": workout.minutes,
            "kcal_burned": workout.kcal_burned,
        }
        answer = await self._ask(self.analyzer.correct_activity(ctx, stored), message, lang)
        if answer is None:
            return
        text = answer.reply_text
        if answer.is_correction:
            await self._apply_to_workout(workout.id, answer)
            text += "\n\n" + t(
                "activity_corrected_line", lang, old=workout.kcal_burned, kcal=answer.kcal_burned
            )
            if answer.minutes:
                text += t("activity_corrected_minutes", lang, minutes=answer.minutes)
        await self.pipeline.send_html(chat_id, text, reply_to=message.message_id)
        log.info(
            "workout reply answered",
            extra={"chat_id": chat_id, "corrected": answer.is_correction},
        )

    async def _apply_to_workout(self, activity_id: int, c: ActivityCorrection) -> None:
        async with self.db.session() as session:
            row = await session.get(Activity, activity_id)
            if row is None:  # undone meanwhile
                return
            if c.description.strip():
                row.description = c.description.strip()[:256]
            row.minutes, row.kcal_burned = c.minutes, c.kcal_burned
            await session.commit()

    async def _apply(self, meal_id: int, c: MealCorrection) -> None:
        async with self.db.session() as session:
            row = await session.get(Meal, meal_id)
            if row is None:  # undone meanwhile
                return
            if c.dish.strip():
                row.dish = c.dish.strip()[:256]
            row.kcal, row.protein_g, row.fat_g, row.carbs_g = (
                c.kcal,
                c.protein_g,
                c.fat_g,
                c.carbs_g,
            )
            row.alcohol_g, row.fiber_g = c.alcohol_g, c.fiber_g
            row.health_score = c.health_score
            row.macros_source = "corrected"
            await session.commit()
