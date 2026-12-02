"""Meal processing: download images → Claude → store → reply in the chat."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import ReplyParameters

from .analyzer import (
    SUPPORTED_MEDIA_TYPES,
    AnalysisContext,
    Analyzer,
    AnalyzerError,
    ImageData,
)
from .config import Settings
from .db import repo, stats
from .db.models import Meal, utcnow
from .db.repo import Database
from .i18n import t
from .meal_buffer import BufferedMeal
from .ratelimit import RateLimiter

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
_TAG_RE = re.compile(r"<[^>]+>")


def _is_parse_error(e: Exception) -> bool:
    return "can't parse entities" in str(e).lower()


def strip_html(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text))


@dataclass
class _MealState:
    meal_id: int | None
    reply_message_id: int | None
    updated: float


class MealPipeline:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        analyzer: Analyzer,
        settings: Settings,
        rate_limiter: RateLimiter,
    ) -> None:
        self.bot = bot
        self.db = db
        self.analyzer = analyzer
        self.settings = settings
        self.rate_limiter = rate_limiter
        self._locks: dict[str, asyncio.Lock] = {}
        self._state: dict[str, _MealState] = {}

    # ------------------------------------------------------------------ helpers

    def _prune(self) -> None:
        cutoff = time.monotonic() - max(600.0, self.settings.meal_window_seconds * 5)
        for token in [k for k, v in self._state.items() if v.updated < cutoff]:
            self._state.pop(token, None)
            lock = self._locks.get(token)
            if lock is not None and not lock.locked():
                self._locks.pop(token, None)

    async def send_html(
        self, chat_id: int, text: str, *, reply_to: int | None = None, edit_id: int | None = None
    ) -> int | None:
        """Send (or edit) an HTML message; falls back to plain text if Telegram rejects HTML."""

        async def attempt(body: str, parse_mode: ParseMode | None) -> int:
            if edit_id is not None:
                try:
                    await self.bot.edit_message_text(
                        body, chat_id=chat_id, message_id=edit_id, parse_mode=parse_mode
                    )
                    return edit_id
                except TelegramBadRequest as e:
                    if _is_parse_error(e):
                        raise
                    if "not modified" in str(e).lower():
                        return edit_id
                    # Message deleted or too old to edit: send a new one.
            msg = await self.bot.send_message(
                chat_id,
                body,
                parse_mode=parse_mode,
                reply_parameters=(
                    ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
                    if reply_to
                    else None
                ),
            )
            return msg.message_id

        try:
            return await attempt(text, ParseMode.HTML)
        except TelegramBadRequest as e:
            if not _is_parse_error(e):
                log.warning("telegram send failed", extra={"chat_id": chat_id, "err": str(e)})
                return None
        except TelegramAPIError as e:
            log.warning("telegram send failed", extra={"chat_id": chat_id, "err": str(e)})
            return None
        try:
            return await attempt(strip_html(text), None)
        except TelegramAPIError as e:
            log.warning("telegram send failed", extra={"chat_id": chat_id, "err": str(e)})
            return None

    async def _download(self, meal: BufferedMeal) -> list[ImageData]:
        images: list[ImageData] = []
        for item in meal.items:
            if item.media_type not in SUPPORTED_MEDIA_TYPES:
                continue
            buf = await self.bot.download(item.file_id)
            if buf is None:
                continue
            data = buf.read()
            if len(data) > MAX_IMAGE_BYTES:
                log.info("image too large, skipped", extra={"chat_id": meal.chat_id})
                continue
            images.append(
                ImageData(base64.standard_b64encode(data).decode("ascii"), item.media_type)
            )
        return images

    def summary_day(self, now_local: datetime):
        day = now_local.date()
        if now_local.hour < self.settings.summary_cutoff_hour:
            day -= timedelta(days=1)
        return day

    # ------------------------------------------------------------------ main entry

    async def process(
        self,
        meal: BufferedMeal,
        *,
        replace_meal_id: int | None = None,
        eaten_at: datetime | None = None,
    ) -> None:
        """Analyse a meal. ``replace_meal_id``/``eaten_at`` are used by /review."""
        self._prune()
        lock = self._locks.setdefault(meal.token, asyncio.Lock())
        async with lock:
            await self._process_locked(meal, replace_meal_id, eaten_at)

    async def _process_locked(
        self, meal: BufferedMeal, replace_meal_id: int | None, eaten_at: datetime | None
    ) -> None:
        s = self.settings
        lang = s.default_language
        chat_id = meal.chat_id
        prev = self._state.get(meal.token)
        reply_to = meal.first_message_id

        if not self.rate_limiter.hit(meal.user_id):
            await self.send_html(
                chat_id,
                t("errors.rate_limited", lang, limit=s.rate_limit_per_hour),
                reply_to=reply_to,
            )
            return

        with contextlib.suppress(TelegramAPIError):
            await self.bot.send_chat_action(chat_id, ChatAction.TYPING)

        try:
            images = await self._download(meal)
        except TelegramAPIError:
            log.warning("photo download failed", extra={"chat_id": chat_id})
            await self.send_html(chat_id, t("errors.download", lang), reply_to=reply_to)
            return
        if not images:
            await self.send_html(chat_id, t("errors.unsupported_image", lang), reply_to=reply_to)
            return

        now_utc = eaten_at or utcnow()
        now_local = now_utc.replace(tzinfo=UTC).astimezone(s.tz)
        replaced_id = replace_meal_id or (prev.meal_id if prev else None)

        async with self.db.session() as session:
            user = await repo.upsert_user(
                session,
                user_id=meal.user_id,
                chat_id=chat_id,
                first_name=meal.first_name,
                username=meal.username,
                roast_default=s.roast_default,
            )
            lang = user.language or s.default_language
            before = await stats.daily_totals(
                session, user.id, now_local.date(), s.tz, exclude_meal_id=replaced_id
            )
            jokes = await repo.recent_jokes(session, user.id, s.joke_history_size)
            goal, roast = user.daily_kcal_goal, user.roast_level
            await session.commit()

        ctx = AnalysisContext(
            language=t("language_name", lang),
            roast_level=roast,
            first_name=meal.first_name,
            local_time=now_local.strftime("%Y-%m-%d %H:%M (%A)"),
            caption=meal.caption,
            daily_goal=goal,
            today_before={
                "kcal": before.kcal,
                "protein_g": before.protein_g,
                "fat_g": before.fat_g,
                "carbs_g": before.carbs_g,
                "meals_logged": before.meals,
            },
            recent_jokes=jokes,
        )

        try:
            result = await self.analyzer.analyze(images, ctx)
        except AnalyzerError as e:
            log.error("analysis failed", extra={"chat_id": chat_id, "err": str(e)})
            await self.send_html(chat_id, t("errors.api", lang), reply_to=reply_to)
            return

        edit_id = prev.reply_message_id if prev else None
        if not result.ok:
            text = result.fallback_text or t("errors.unparsed", lang)
            reply_id = await self.send_html(chat_id, text, reply_to=reply_to, edit_id=edit_id)
            self._state[meal.token] = _MealState(
                prev.meal_id if prev else None, reply_id, time.monotonic()
            )
            return

        a = result.analysis
        assert a is not None
        stored_meal_id: int | None = prev.meal_id if prev else None
        lines = [a.reply_text]
        async with self.db.session() as session:
            if a.kind == "meal":
                if replaced_id:
                    await repo.delete_meal(session, replaced_id)
                row = await repo.add_meal(
                    session,
                    Meal(
                        user_id=meal.user_id,
                        chat_id=chat_id,
                        message_id=meal.first_message_id,
                        source_message_ids=",".join(str(m) for m in meal.message_ids),
                        eaten_at=now_utc,
                        dish=a.dish[:256],
                        kcal=a.kcal,
                        protein_g=a.protein_g,
                        fat_g=a.fat_g,
                        carbs_g=a.carbs_g,
                        macros_source=a.macros_source,
                        health_score=a.health_score,
                        is_junk=a.is_junk,
                        kind="meal",
                    ),
                )
                stored_meal_id = row.id
                await repo.add_joke(session, meal.user_id, a.joke)
                total = before.kcal + a.kcal if before.source != "summary" else before.kcal
                lines.append("")
                lines.append(
                    t(
                        "meal.footer",
                        lang,
                        kcal=a.kcal,
                        protein=a.protein_g,
                        fat=a.fat_g,
                        carbs=a.carbs_g,
                        source=t(f"meal.source.{a.macros_source}", lang),
                    )
                )
                lines.append(
                    t("meal.today_goal", lang, total=total, goal=goal)
                    if goal
                    else t("meal.today", lang, total=total)
                )
            elif a.kind == "daily_summary":
                day = self.summary_day(now_local)
                await repo.upsert_daily_summary(
                    session,
                    user_id=meal.user_id,
                    day=day,
                    kcal=a.kcal,
                    protein_g=a.protein_g,
                    fat_g=a.fat_g,
                    carbs_g=a.carbs_g,
                    source="screenshot",
                )
                await repo.add_joke(session, meal.user_id, a.joke)
                lines.append("")
                lines.append(
                    t(
                        "summary.saved",
                        lang,
                        date=day.strftime("%d.%m"),
                        kcal=a.kcal,
                        protein=a.protein_g,
                        fat=a.fat_g,
                        carbs=a.carbs_g,
                    )
                )
            await session.commit()

        reply_id = await self.send_html(
            chat_id, "\n".join(lines), reply_to=reply_to, edit_id=edit_id
        )
        if stored_meal_id and reply_id and a.kind == "meal":
            async with self.db.session() as session:
                row = await session.get(Meal, stored_meal_id)
                if row is not None:
                    row.reply_message_id = reply_id
                    await session.commit()
        self._state[meal.token] = _MealState(
            stored_meal_id if a.kind == "meal" else (prev.meal_id if prev else None),
            reply_id,
            time.monotonic(),
        )
        log.info(
            "meal processed",
            extra={"chat_id": chat_id, "kind": a.kind, "images": len(images), "rev": meal.revision},
        )
