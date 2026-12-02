"""Evening reminder and weekly recap jobs (idempotent via the job_runs table)."""

from __future__ import annotations

import logging
import random
from datetime import UTC, date, datetime

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .analyzer import Analyzer, AnalyzerError
from .config import Settings
from .db import repo, stats
from .db.models import utcnow
from .db.repo import Database
from .formatting import format_top, mention
from .i18n import t

log = logging.getLogger(__name__)

REMINDER_JOB = "reminder"
RECAP_JOB = "recap"


def local_today(settings: Settings, now_utc: datetime | None = None) -> date:
    now = now_utc or utcnow()
    return now.replace(tzinfo=UTC).astimezone(settings.tz).date()


async def send_reminders(
    bot: Bot,
    db: Database,
    settings: Settings,
    *,
    now_utc: datetime | None = None,
    rng: random.Random | None = None,
) -> dict[int, bool]:
    """Post the evening reminder to each allowed chat once per local day.

    Returns chat_id -> whether a message was sent.
    """
    today = local_today(settings, now_utc)
    lang = settings.default_language
    sent: dict[int, bool] = {}
    for chat_id in settings.allowed_chat_ids:
        sent[chat_id] = False
        async with db.session() as session:
            if await repo.job_last_sent(session, REMINDER_JOB, chat_id) == today:
                continue
            targets = await stats.reminder_targets(session, chat_id, today, settings.tz)
        if targets:
            mentions = ", ".join(mention(u.id, u.first_name or u.username or "") for u in targets)
            text = t("reminder.templates", lang, rng=rng, mentions=mentions)
            try:
                await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
            except TelegramAPIError as e:
                log.warning("reminder send failed", extra={"chat_id": chat_id, "err": str(e)})
                continue
            sent[chat_id] = True
        # Mark as done even if nobody needed a reminder, so a restart doesn't post later.
        async with db.session() as session:
            await repo.mark_job_sent(session, REMINDER_JOB, chat_id, today)
            await session.commit()
    return sent


async def send_recaps(
    bot: Bot,
    db: Database,
    settings: Settings,
    analyzer: Analyzer | None,
    *,
    now_utc: datetime | None = None,
) -> dict[int, bool]:
    today = local_today(settings, now_utc)
    lang = settings.default_language
    sent: dict[int, bool] = {}
    for chat_id in settings.allowed_chat_ids:
        sent[chat_id] = False
        async with db.session() as session:
            if await repo.job_last_sent(session, RECAP_JOB, chat_id) == today:
                continue
            boards = await stats.leaderboards(session, chat_id, today, "week", settings.tz)
        if boards.empty:
            text = None
        else:
            text = None
            if analyzer is not None:
                try:
                    body = await analyzer.recap(boards.as_dict(), t("language_name", lang))
                    text = body
                except AnalyzerError as e:
                    log.warning("recap generation failed", extra={"err": str(e)})
            if not text:
                text = "\n\n".join(
                    [t("recap.header", lang), format_top(boards, lang), t("recap.footer", lang)]
                )
        if text:
            try:
                await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
            except TelegramAPIError:
                try:
                    fallback = "\n\n".join(
                        [t("recap.header", lang), format_top(boards, lang), t("recap.footer", lang)]
                    )
                    await bot.send_message(chat_id, fallback, parse_mode=ParseMode.HTML)
                except TelegramAPIError as e:
                    log.warning("recap send failed", extra={"chat_id": chat_id, "err": str(e)})
                    continue
            sent[chat_id] = True
        async with db.session() as session:
            await repo.mark_job_sent(session, RECAP_JOB, chat_id, today)
            await session.commit()
    return sent


def create_scheduler(
    bot: Bot, db: Database, settings: Settings, analyzer: Analyzer | None
) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=settings.tz)
    common = {"misfire_grace_time": 3600, "coalesce": True, "max_instances": 1}
    scheduler.add_job(
        send_reminders,
        CronTrigger(
            hour=settings.reminder_time.hour,
            minute=settings.reminder_time.minute,
            timezone=settings.tz,
        ),
        args=[bot, db, settings],
        id=REMINDER_JOB,
        **common,
    )
    scheduler.add_job(
        send_recaps,
        CronTrigger(
            day_of_week=settings.recap_day,
            hour=settings.recap_time.hour,
            minute=settings.recap_time.minute,
            timezone=settings.tz,
        ),
        args=[bot, db, settings, analyzer],
        id=RECAP_JOB,
        **common,
    )
    return scheduler
