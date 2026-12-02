"""Entry point: wires settings, DB, Claude, Telegram polling, scheduler and health server."""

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
from .analyzer import Analyzer, load_prompt
from .config import Settings
from .db.repo import Database
from .handlers import commands, photos
from .health import HealthState, start_health_server
from .logging_setup import setup_logging
from .meal_buffer import MealBuffer
from .migrate import upgrade_to_head
from .pipeline import MealPipeline
from .ratelimit import RateLimiter
from .scheduler import create_scheduler

log = logging.getLogger("porciya_bot")

BOT_COMMANDS = [
    ("help", "Довідка"),
    ("today", "Що з'їдено сьогодні"),
    ("stats", "Моя статистика [week|month]"),
    ("top", "Рейтинги чату [week|month]"),
    ("goal", "Денна ціль, ккал"),
    ("roast", "Рівень підколок off|soft|spicy"),
    ("review", "Переоцінити фото (у відповідь)"),
    ("chatid", "ID чату"),
    ("forgetme", "Видалити мої дані"),
]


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
    analyzer = Analyzer(
        client,
        model=settings.anthropic_model,
        max_tokens=settings.max_tokens,
        system_prompt=load_prompt(settings.prompts_dir, "review.md"),
        recap_prompt=load_prompt(settings.prompts_dir, "recap.md"),
        effort=settings.anthropic_effort,
        use_fallbacks=settings.anthropic_fallbacks,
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
    log.info("bot identity", extra={"username": me.username, "version": __version__})

    pipeline = MealPipeline(bot, db, analyzer, settings, RateLimiter(settings.rate_limit_per_hour))
    buffer = MealBuffer(
        pipeline.process,
        window=settings.meal_window_seconds,
        debounce=settings.debounce_seconds,
        max_images=settings.max_images_per_meal,
    )

    dp = Dispatcher()
    dp.message.outer_middleware(AllowlistMiddleware(settings))
    dp.include_router(commands.build_router(settings, db, pipeline))
    dp.include_router(photos.build_router(buffer))

    scheduler = create_scheduler(bot, db, settings, analyzer)

    @dp.startup()
    async def on_startup() -> None:
        try:
            await bot.set_my_commands(
                [BotCommand(command=c, description=d) for c, d in BOT_COMMANDS]
            )
        except Exception:
            log.warning("set_my_commands failed", exc_info=True)
        scheduler.start()
        health.polling_started = True
        log.info(
            "polling started",
            extra={"allowed_chats": len(settings.allowed_chat_ids), "tz": settings.timezone},
        )

    @dp.shutdown()
    async def on_shutdown() -> None:
        health.polling_started = False
        scheduler.shutdown(wait=False)
        await buffer.aclose()

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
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
