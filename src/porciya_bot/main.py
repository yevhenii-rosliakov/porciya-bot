"""Entry point: wires settings, DB, Claude, Telegram polling and the health server."""

from __future__ import annotations

import asyncio
import logging

import anthropic
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from . import __version__, i18n
from .access import AllowlistMiddleware
from .analyzer import Analyzer, Prompts
from .changelog import announce, load_changelog
from .chat import BotIdentity, ChatResponder
from .config import Settings
from .db.repo import Database
from .handlers import admin, chat, commands, photos
from .health import HealthState, start_health_server
from .llm import LLMClient, ModelRouter, Task
from .logging_setup import setup_logging
from .meal_buffer import MealBuffer
from .migrate import upgrade_to_head
from .pipeline import MealPipeline
from .profile_factors import backfill_factors
from .ratelimit import Quota
from .scheduler import Scheduler
from .usage import UsageRecorder

log = logging.getLogger("porciya_bot")

# On shutdown: how long updates being handled (/eat, chat replies) and then buffered meals
# (and a scheduled post) may take to finish. One analysis is up to half a dozen Claude calls.
# Together they must fit in terminationGracePeriodSeconds (Helm) and stop_grace_period
# (docker-compose).
HANDLERS_SHUTDOWN_SECONDS = 30
MEALS_SHUTDOWN_SECONDS = 75

# Command menu; descriptions come from each locale's ``commands`` section.
BOT_COMMANDS = [
    "help",
    "today",
    "week",
    "top",
    "eat",
    "undo",
    "weight",
    "profile",
    "age",
    "height",
    "sex",
    "activity",
    "about",
    "tz",
    "remind",
    "lang",
    "chatid",
    "forgetme",
]


def command_menu(lang: str) -> list[BotCommand]:
    return [BotCommand(command=c, description=i18n.t(f"commands.{c}", lang)) for c in BOT_COMMANDS]


async def amain(settings: Settings) -> None:
    i18n.load_locales(settings.locales_dir, settings.default_language)

    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(upgrade_to_head, settings.migrations_dir, settings.sync_db_url)
    log.info("migrations applied", extra={"db": str(settings.db_path)})

    db = Database(settings.db_url)
    health = HealthState()
    health_runner = await start_health_server(health, db, settings.health_port)

    client = anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(),
        max_retries=settings.anthropic_max_retries,
        timeout=settings.anthropic_timeout_seconds,
    )
    router = ModelRouter(settings)
    analyzer = Analyzer(
        LLMClient(client, router, UsageRecorder(db)),
        Prompts.load(settings.prompts_dir),
        min_confidence=settings.extract_min_confidence,
    )

    bot = Bot(
        settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    try:
        me = await bot.get_me()
    except Exception as e:
        log.critical("Telegram getMe failed, check TELEGRAM_BOT_TOKEN", extra={"err": str(e)})
        await bot.session.close()
        await client.close()
        await health_runner.cleanup()
        await db.dispose()
        raise SystemExit(1) from None
    health.getme_ok = True
    log.info(
        "bot identity",
        extra={
            "username": me.username,
            "version": __version__,
            "models": {str(task): router.get_model(task) for task in Task},
        },
    )

    quota = Quota(
        db,
        per_hour=settings.rate_limit_per_hour,
        daily_cap=settings.daily_analysis_cap,
        tz=settings.tz,
    )
    pipeline = MealPipeline(bot, db, analyzer, settings, quota)
    buffer = MealBuffer(
        pipeline.process,
        window=settings.meal_window_seconds,
        debounce=settings.debounce_seconds,
        max_images=settings.max_images_per_meal,
    )

    identity = BotIdentity(id=me.id, username=me.username or "")
    responder = ChatResponder(
        bot,
        db,
        analyzer,
        settings,
        quota,
        pipeline,
        identity,
    )
    scheduler = Scheduler(db, settings, analyzer, quota, pipeline.send_html)
    releases = load_changelog(settings.changelog_path)

    dp = Dispatcher()
    dp.message.outer_middleware(AllowlistMiddleware(settings))
    dp.include_router(admin.build_router(settings, db))
    dp.include_router(commands.build_router(settings, db, pipeline, analyzer))
    dp.include_router(photos.build_router(buffer, identity))
    dp.include_router(chat.build_router(responder))

    @dp.startup()
    async def on_startup() -> None:
        try:
            # The default menu, plus one per other locale for Telegram clients in that language.
            await bot.set_my_commands(command_menu(settings.default_language))
            for lang in i18n.available_languages():
                if lang != settings.default_language:
                    await bot.set_my_commands(command_menu(lang), language_code=lang)
        except Exception:
            log.warning("set_my_commands failed", exc_info=True)
        try:
            updated = await backfill_factors(db, analyzer)
            if updated:
                log.info("activity factors backfilled", extra={"users": updated})
        except Exception:
            log.warning("activity factor backfill failed", exc_info=True)
        try:
            await announce(
                lambda chat_id, text: pipeline.send_html(chat_id, text),
                db,
                settings.allowed_chat_ids,
                releases,
                settings.default_language,
            )
        except Exception:
            log.warning("whats-new announcement failed", exc_info=True)
        scheduler.start()
        health.polling_started = True
        log.info(
            "polling started",
            extra={"allowed_chats": len(settings.allowed_chat_ids), "tz": settings.timezone},
        )

    @dp.shutdown()
    async def on_shutdown() -> None:
        health.polling_started = False
        await asyncio.gather(
            buffer.aclose(MEALS_SHUTDOWN_SECONDS), scheduler.aclose(MEALS_SHUTDOWN_SECONDS)
        )

    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            tasks_shutdown_timeout=HANDLERS_SHUTDOWN_SECONDS,
        )
    finally:
        await bot.session.close()
        await client.close()
        await health_runner.cleanup()
        await db.dispose()


def run() -> None:
    settings = Settings()  # type: ignore[call-arg]
    setup_logging(settings.log_level)
    asyncio.run(amain(settings))


if __name__ == "__main__":
    run()
