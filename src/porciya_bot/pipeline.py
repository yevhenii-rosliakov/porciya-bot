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
from datetime import date, timedelta
from typing import Any

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import ReplyParameters
from aiohttp import ClientError

from .analyzer import (
    SUPPORTED_MEDIA_TYPES,
    ActivityLog,
    ActivityReview,
    Analyzer,
    AnalyzerError,
    DayReview,
    ImageData,
    Macros,
    MealContext,
    MealReview,
    ReviewResult,
)
from .backdate import split_backdate
from .config import Settings
from .db import repo, stats
from .db.models import Activity, DailySummary, Meal, utcnow
from .db.repo import Database
from .i18n import t
from .images import shrink
from .maintenance import observed_maintenance
from .meal_buffer import BufferedMeal
from .profile import profile_payload
from .ratelimit import REVISION, Quota, Verdict
from .split import split_html
from .usage import attributed_to

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 5 * 1024 * 1024
_TAG_RE = re.compile(r"<[^>]+>")


def _is_parse_error(e: Exception) -> bool:
    return "can't parse entities" in str(e).lower()


def strip_html(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text))


@dataclass
class _Outcome:
    """What one meal turned out to be, and the reply for it."""

    kind: str  # meal | daily_summary | activity | not_food | menu_only | unreadable
    result: ReviewResult | None = None
    macros: Macros | None = None
    activity: ActivityLog | None = None
    # A macro screenshot was part of the meal (read by extraction or by the reviewer).
    had_screenshot: bool = False
    # A restaurant menu / dish card was part of the meal.
    had_menu: bool = False
    text: str | None = None
    # The role each image was given (after the fixes below), for the logs.
    roles: list[str] | None = None


@dataclass
class _MealState:
    meal_id: int | None
    reply_message_id: int | None
    updated: float
    activity_id: int | None = None
    # The day whose summary this photo message stored.
    summary_day: date | None = None


class MealPipeline:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        analyzer: Analyzer,
        settings: Settings,
        quota: Quota,
    ) -> None:
        self.bot = bot
        self.db = db
        self.analyzer = analyzer
        self.settings = settings
        self.quota = quota
        self._locks: dict[str, asyncio.Lock] = {}
        self._state: dict[str, _MealState] = {}
        # One big image at a time: decoding several at once could run the pod out of memory.
        self._shrinking = asyncio.Lock()
        # Over-long messages: (chat, first part's id) → the ids of the other parts.
        self._tails: dict[tuple[int, int], list[int]] = {}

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
        """Send (or edit) an HTML message, as several messages if it's over Telegram's limit.

        The first one is the edit or the reply, and its id is returned (None if it failed)."""
        first, *rest = split_html(text)
        message_id = await self._send_one(chat_id, first, reply_to=reply_to, edit_id=edit_id)
        if edit_id is not None:
            # What followed the message before the edit is out of date now.
            for old in self._tails.pop((chat_id, edit_id), []):
                with contextlib.suppress(TelegramAPIError):
                    await self.bot.delete_message(chat_id, old)
        if message_id is None:
            return None
        sent = [await self._send_one(chat_id, part) for part in rest]
        if tail := [mid for mid in sent if mid is not None]:
            self._tails[chat_id, message_id] = tail
        return message_id

    async def _send_one(
        self, chat_id: int, text: str, *, reply_to: int | None = None, edit_id: int | None = None
    ) -> int | None:
        """One message; falls back to plain text if Telegram rejects the HTML."""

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

    async def _download(self, meal: BufferedMeal) -> tuple[list[ImageData], str | None]:
        """The usable images, and why the last skipped one was skipped (an i18n key)."""
        images: list[ImageData] = []
        skipped: str | None = None
        for item in meal.items:
            if item.media_type not in SUPPORTED_MEDIA_TYPES:
                # HEIC from iPhones sent "as a file", TIFF, SVG...: Claude can't read them.
                log.info(
                    "unsupported image type, skipped",
                    extra={"chat_id": meal.chat_id, "media_type": item.media_type},
                )
                skipped = "errors.unsupported_image"
                continue
            buf = await self.bot.download(item.file_id)
            if buf is None:
                continue
            data = buf.read()
            media_type = item.media_type
            if len(data) > MAX_IMAGE_BYTES:
                async with self._shrinking:
                    smaller = await asyncio.to_thread(shrink, data, MAX_IMAGE_BYTES)
                if smaller is None:
                    log.info("image too large, skipped", extra={"chat_id": meal.chat_id})
                    skipped = "errors.image_too_large"
                    continue
                data, media_type = smaller, "image/jpeg"
            images.append(ImageData(base64.standard_b64encode(data).decode("ascii"), media_type))
        return images, skipped

    async def user_language(self, user_id: int) -> str:
        async with self.db.session() as session:
            user = await repo.get_user(session, user_id)
        return (user.language if user else None) or self.settings.default_language

    async def limit_reply(self, verdict: Verdict, kind: str, lang: str) -> str | None:
        """The message for a refused analysis, or None if it was allowed."""
        if verdict is Verdict.OK:
            return None
        if verdict is Verdict.DAILY_CAP:
            return t("errors.daily_cap", lang)
        key = "errors.rate_limited" if kind == "meal" else "errors.chat_rate_limited"
        return t(key, lang, limit=self.settings.rate_limit_per_hour)

    # ------------------------------------------------------------------ main entry

    async def process(self, meal: BufferedMeal) -> None:
        """Analyse a meal (or a revision of one, which replaces the earlier result)."""
        self._prune()
        lock = self._locks.setdefault(meal.token, asyncio.Lock())
        async with lock:
            with attributed_to(meal.user_id, meal.chat_id, meal.first_name, meal.username):
                await self._process_locked(meal)

    async def _process_locked(self, meal: BufferedMeal) -> None:
        s = self.settings
        lang = await self.user_language(meal.user_id)
        chat_id = meal.chat_id
        prev = self._state.get(meal.token)
        reply_to = meal.first_message_id

        yesterday_at, caption = split_backdate(meal.captions)

        # A follow-up photo to a meal that was already analysed doesn't use up the user's
        # hourly limit. (After a refused or failed first pass there's no state, so the
        # follow-up is that meal's one normal use.)
        kind = "meal" if prev is None else REVISION
        refused = await self.limit_reply(
            await self.quota.take(meal.user_id, chat_id, kind), "meal", lang
        )
        if refused:
            await self.send_html(chat_id, refused, reply_to=reply_to)
            return

        with contextlib.suppress(TelegramAPIError):
            await self.bot.send_chat_action(chat_id, ChatAction.TYPING)

        images: list[ImageData] = []
        if meal.items:
            try:
                images, skipped = await self._download(meal)
            except TelegramAPIError, ClientError, TimeoutError:
                # aiogram lets the file server's HTTP errors and timeouts through as they are.
                log.warning("photo download failed", extra={"chat_id": chat_id})
                await self.quota.give_back(meal.user_id, chat_id, kind)
                await self.send_html(chat_id, t("errors.download", lang), reply_to=reply_to)
                return
            if not images:
                await self.quota.give_back(meal.user_id, chat_id, kind)
                await self.send_html(
                    chat_id, t(skipped or "errors.unsupported_image", lang), reply_to=reply_to
                )
                return
        elif not caption:
            await self.quota.give_back(meal.user_id, chat_id, kind)
            return

        now_utc = utcnow()
        # A revision replaces whatever the earlier pass stored (a meal or a workout).
        replaced_id = prev.meal_id if prev else None
        replaced_activity_id = prev.activity_id if prev else None

        async with self.db.session() as session:
            user = await repo.upsert_user(
                session,
                user_id=meal.user_id,
                chat_id=chat_id,
                first_name=meal.first_name,
                username=meal.username,
            )
            lang = user.language or s.default_language
            clock = s.clock_for(user.timezone)
            # When it was eaten (or done), and the day it counts for.
            event_at, day = now_utc, clock.day_of(now_utc)
            if yesterday_at is not None:
                day -= timedelta(days=1)
                event_at = clock.at(day, yesterday_at)
            before = await stats.daily_totals(
                session,
                user.id,
                day,
                clock,
                exclude_meal_id=replaced_id,
                exclude_activity_id=replaced_activity_id,
            )
            jokes = await repo.recent_jokes(session, user.id, s.joke_history_size)
            entries = await repo.weights(session, user.id)
            profile = profile_payload(
                user,
                entries,
                burned_today=before.burned_kcal,
                eatback=s.workout_eatback,
                observed_maintenance=await observed_maintenance(
                    session, user, entries, day, clock, s.workout_eatback
                ),
            )
            previous = (
                await repo.latest_meal(
                    session,
                    user.id,
                    now_utc - timedelta(minutes=s.resend_window_minutes),
                    exclude_id=replaced_id,
                )
                if s.resend_window_minutes and yesterday_at is None
                else None
            )
            await session.commit()

        ctx = MealContext(
            language=t("language_name", lang),
            first_name=meal.first_name,
            local_time=clock.local(event_at).strftime("%Y-%m-%d %H:%M (%A)"),
            caption=caption,
            for_yesterday=yesterday_at is not None,
            today_before={
                "kcal": before.kcal,
                "protein_g": before.protein_g,
                "fat_g": before.fat_g,
                "carbs_g": before.carbs_g,
                "fiber_g": before.fiber_g,
                "alcohol_g": before.alcohol_g,
                "meals_logged": before.meals,
                "from_daily_summary_screenshot": before.source == "summary",
                "burned_kcal": before.burned_kcal,
                "workouts_logged": before.activities,
            },
            recent_jokes=jokes,
            profile=profile,
        )

        previous_meal = (
            {
                "dish": previous.dish,
                "minutes_ago": max(0, round((now_utc - previous.eaten_at).total_seconds() / 60)),
                "kcal": previous.kcal,
                "protein_g": previous.protein_g,
                "fat_g": previous.fat_g,
                "carbs_g": previous.carbs_g,
                "alcohol_g": previous.alcohol_g,
                "fiber_g": previous.fiber_g,
                "meal_type": previous.meal_type,
                "macros_from": previous.macros_source,
                "health_score": previous.health_score,
            }
            if previous is not None
            else None
        )

        try:
            outcome = await self._analyze(images, ctx, day, lang, previous_meal)
        except AnalyzerError as e:
            log.error("analysis failed", extra={"chat_id": chat_id, "err": str(e)})
            await self.quota.give_back(meal.user_id, chat_id, kind)
            await self.send_html(chat_id, t("errors.api", lang), reply_to=reply_to)
            return

        edit_id = prev.reply_message_id if prev else None
        summary_day = prev.summary_day if prev else None
        result = outcome.result
        if result is None or not result.ok:
            # Nothing to store: a short reply, an unreadable screenshot, or a review that
            # came back as plain text.
            text = outcome.text or (result.fallback_text if result else None)
            reply_id = await self.send_html(
                chat_id, text or t("errors.unparsed", lang), reply_to=reply_to, edit_id=edit_id
            )
            self._state[meal.token] = _MealState(
                replaced_id, reply_id, time.monotonic(), replaced_activity_id, summary_day
            )
            log.info(
                "meal processed",
                extra={"chat_id": chat_id, "kind": outcome.kind, "roles": outcome.roles},
            )
            return

        review = result.review
        weight_g = 0  # grams logged in the app, shown above the macro lines
        stored_meal_id: int | None = None
        stored_activity_id: int | None = None
        # What was stored, as (model, primary key), to save the reply's message id on it.
        stored: tuple[type[Meal | Activity | DailySummary], Any] | None = None
        numbers: dict[str, int] | None = outcome.macros.as_dict() if outcome.macros else None
        async with self.db.session() as session:
            if replaced_id:
                await repo.delete_meal(session, replaced_id)
            if replaced_activity_id:
                await repo.delete_activity(session, replaced_activity_id)
            if isinstance(review, MealReview):
                # The same meal resent with corrections replaces the earlier one (and keeps
                # its time) instead of being counted twice.
                eaten_at, logged_at = event_at, now_utc
                if review.same_meal_as_previous and previous is not None:
                    await repo.delete_meal(session, previous.id)
                    eaten_at = previous.eaten_at
                    # A day summary posted in between already has this meal in it.
                    logged_at = previous.logged_at or previous.eaten_at
                # The screenshot is for some other food: its numbers don't describe this
                # plate, so the photo estimate is stored instead.
                mismatch = review.screenshot_matches_photo == "mismatch"
                if summary_day is not None and not mismatch:
                    # The first pass took this meal's screenshot for a whole day's totals.
                    # On a mismatch it really was the day's, so that summary stays.
                    await repo.delete_daily_summary(session, meal.user_id, summary_day)
                    summary_day = None
                numbers = {
                    "kcal": review.kcal,
                    "protein_g": review.protein_g,
                    "fat_g": review.fat_g,
                    "carbs_g": review.carbs_g,
                    "alcohol_g": review.alcohol_g,
                    "fiber_g": review.fiber_g,
                }
                if outcome.macros and not mismatch:
                    # A kcal-only screenshot keeps its kcal; the reviewer estimates
                    # protein/fat/carbs from the logged items.
                    numbers |= outcome.macros.logged()
                # The app screenshot is the source of truth: numbers read by extraction,
                # else by the reviewer itself (macros_from). Otherwise it's a photo estimate.
                from_screenshot = not mismatch and (
                    outcome.macros is not None
                    or (outcome.had_screenshot and review.macros_from == "screenshot")
                )
                # The app's entry pasted as text: trusted like a screenshot.
                from_text_log = (
                    not from_screenshot
                    and not mismatch
                    and bool(caption)
                    and review.macros_from == "text_log"
                )
                from_menu = outcome.had_menu and review.macros_from == "menu"
                macros_source = (
                    "screenshot"
                    if from_screenshot
                    else "text_log"
                    if from_text_log
                    else "menu"
                    if from_menu
                    else "estimate"
                    if images
                    else "text"
                )
                if from_screenshot:
                    weight_g = outcome.macros.weight_g if outcome.macros else review.logged_weight_g
                elif from_text_log:
                    weight_g = review.logged_weight_g
                row = await repo.add_meal(
                    session,
                    Meal(
                        user_id=meal.user_id,
                        chat_id=chat_id,
                        message_id=meal.first_message_id,
                        source_message_ids=",".join(str(m) for m in meal.message_ids),
                        eaten_at=eaten_at,
                        logged_at=logged_at,
                        dish=review.dish[:256],
                        **numbers,
                        macros_source=macros_source,
                        estimated_kcal=review.estimated_kcal or None,
                        meal_type=review.meal_type,
                        health_score=review.health_score,
                        is_junk=review.is_junk,
                        kind="meal",
                    ),
                )
                stored_meal_id = row.id
                stored = (Meal, row.id)
            elif isinstance(review, DayReview) and outcome.macros is not None:
                summary_day = day
                await repo.upsert_daily_summary(
                    session,
                    user_id=meal.user_id,
                    day=summary_day,
                    **outcome.macros.as_dict(),
                    burned_kcal=outcome.macros.burned_kcal,
                    fiber_g=outcome.macros.fiber_g,
                    source="screenshot",
                    recorded_at=now_utc,
                    chat_id=chat_id,
                    source_message_ids=",".join(str(m) for m in meal.message_ids),
                )
                stored = (DailySummary, (meal.user_id, summary_day))
            elif isinstance(review, ActivityReview) and outcome.activity is not None:
                numbers = None
                done = await repo.add_activity(
                    session,
                    Activity(
                        user_id=meal.user_id,
                        chat_id=chat_id,
                        message_id=meal.first_message_id,
                        source_message_ids=",".join(str(m) for m in meal.message_ids),
                        done_at=event_at,
                        logged_at=now_utc,
                        description=outcome.activity.description[:256],
                        minutes=outcome.activity.minutes,
                        kcal_burned=outcome.activity.kcal_burned,
                    ),
                )
                stored_activity_id = done.id
                stored = (Activity, done.id)
            assert review is not None
            await repo.add_joke(session, meal.user_id, review.joke)
            await session.commit()

        text = review.reply_text
        if outcome.activity is not None:
            text += "\n\n" + t("activity_line", lang, kcal=outcome.activity.kcal_burned)
        if numbers is not None:
            weight = t("weight_line", lang, grams=weight_g) + "\n" if weight_g else ""
            text += (
                "\n\n"
                + weight
                + t(
                    "macros_line",
                    lang,
                    protein=numbers["protein_g"],
                    fat=numbers["fat_g"],
                    carbs=numbers["carbs_g"],
                )
            )
            if numbers.get("alcohol_g"):
                text += "\n" + t("alcohol_line", lang, alcohol=numbers["alcohol_g"])
        if yesterday_at is not None:
            when = f"{day:%d.%m}"
            if not isinstance(review, DayReview):
                when += f", {yesterday_at:%H:%M}"
            text += "\n\n" + t("backdated_line", lang, when=when)
        reply_id = await self.send_html(chat_id, text, reply_to=reply_to, edit_id=edit_id)
        if reply_id and stored:
            async with self.db.session() as session:
                row = await session.get(*stored)
                if row is not None:
                    row.reply_message_id = reply_id
                    await session.commit()
        self._state[meal.token] = _MealState(
            stored_meal_id, reply_id, time.monotonic(), stored_activity_id, summary_day
        )
        log.info(
            "meal processed",
            extra={
                "chat_id": chat_id,
                "kind": outcome.kind,
                "images": len(images),
                "roles": outcome.roles,
                "rev": meal.revision,
                "resent": isinstance(review, MealReview) and review.same_meal_as_previous,
            },
        )

    async def _analyze(
        self,
        images: list[ImageData],
        ctx: MealContext,
        day: date,
        lang: str,
        previous_meal: dict[str, Any] | None = None,
    ) -> _Outcome:
        """classify → (extract) → review / day summary / short reply.

        No images (a meal described in words): straight to the review."""
        if not images:
            ctx.previous_meal = previous_meal
            return _Outcome("meal", await self.analyzer.review([], ctx))
        return await self._analyze_images(images, ctx, day, lang, previous_meal)

    async def _analyze_images(
        self,
        images: list[ImageData],
        ctx: MealContext,
        day: date,
        lang: str,
        previous_meal: dict[str, Any] | None,
    ) -> _Outcome:
        roles = await self.analyzer.classify(images)
        if roles is None:
            # Classification unusable: treat everything as the meal and let the reviewer,
            # which sees all the images, sort it out.
            roles = dict.fromkeys(range(len(images)), "food_photo")
        if "food_photo" in roles.values():
            # A food photo sent together with a "day" or "other" screenshot: the screenshot
            # is almost always this meal's calorie-app entry that the classifier got wrong
            # (e.g. a meal list under its own "Обід 959 ккал" header). Dropping it would
            # lose the source of truth; the reviewer checks it matches the plate anyway.
            for i, role in roles.items():
                if role in ("day_screenshot", "other"):
                    log.info("image relabelled as meal screenshot", extra={"was": role})
                    roles[i] = "meal_screenshot"
        outcome = await self._route(images, roles, ctx, day, lang, previous_meal)
        outcome.roles = [roles[i] for i in range(len(images))]
        return outcome

    async def _route(
        self,
        images: list[ImageData],
        roles: dict[int, str],
        ctx: MealContext,
        day: date,
        lang: str,
        previous_meal: dict[str, Any] | None,
    ) -> _Outcome:

        def having(role: str) -> list[ImageData]:
            return [img for i, img in enumerate(images) if roles[i] == role]

        food, meal_screens, day_screens, activity_screens, menus = (
            having("food_photo"),
            having("meal_screenshot"),
            having("day_screenshot"),
            having("activity_screenshot"),
            having("menu_photo"),
        )

        if food or meal_screens:
            macros = await self.analyzer.extract(meal_screens, "meal") if meal_screens else None
            if not food and macros is None:
                # A screenshot alone is reviewed only if its numbers could be read.
                return _Outcome("unreadable", text=t("errors.unreadable_screenshot", lang))
            ctx.logged_macros = macros.logged() if macros else None
            ctx.previous_meal = previous_meal
            result = await self.analyzer.review(
                food, ctx, screenshots=meal_screens or None, menus=menus or None
            )
            return _Outcome(
                "meal", result, macros, had_screenshot=bool(meal_screens), had_menu=bool(menus)
            )

        if day_screens:
            macros = await self.analyzer.extract(day_screens, "day")
            # Day totals without macros would be stored as 0 g protein/fat/carbs.
            if macros is None or not macros.macros_shown:
                return _Outcome("unreadable", text=t("errors.unreadable_screenshot", lang))
            ctx.logged_macros = {
                **macros.as_dict(),
                "fiber_g": macros.fiber_g,
                "burned_kcal": macros.burned_kcal,
            }
            ctx.summary_date = day.isoformat()
            result = await self.analyzer.summarize_day(day_screens, ctx)
            return _Outcome("daily_summary", result, macros, had_screenshot=True)

        if activity_screens:
            activity = await self.analyzer.extract_activity(activity_screens)
            if activity is None:
                return _Outcome("unreadable", text=t("errors.unreadable_screenshot", lang))
            ctx.activity = activity.model_dump(exclude={"confidence"})
            result = await self.analyzer.review_activity(activity_screens, ctx)
            return _Outcome("activity", result, activity=activity)

        # The model sees a neutral "shared_picture" label: "not_food" primed it to open
        # with "це не їжа". Stats keep the internal "not_food" kind.
        ctx.situation = "menu_only" if menus else "shared_picture"
        text = await self.analyzer.short_reply(images, ctx)
        return _Outcome("menu_only" if menus else "not_food", text=text)
