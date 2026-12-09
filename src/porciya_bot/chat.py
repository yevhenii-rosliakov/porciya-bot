"""Answer text messages addressed to the bot: replies to its messages and @mentions."""

from __future__ import annotations

import contextlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC

from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from .analyzer import Analyzer, AnalyzerError, ChatContext
from .config import Settings
from .db import repo, stats
from .db.models import utcnow
from .db.repo import Database
from .i18n import t
from .pipeline import MealPipeline
from .profile import profile_payload
from .ratelimit import RateLimiter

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
        rate_limiter: RateLimiter,
        pipeline: MealPipeline,
        me: BotIdentity,
    ) -> None:
        self.bot = bot
        self.db = db
        self.analyzer = analyzer
        self.settings = settings
        self.rate_limiter = rate_limiter
        self.pipeline = pipeline
        self.me = me

    def addressed_to_me(self, message: Message) -> bool:
        # In a private chat everything is said to the bot; in groups only replies and mentions.
        if message.chat.type == "private":
            return True
        return is_reply_to_bot(message, self.me) or mentions_bot(message, self.me)

    async def respond(self, message: Message) -> None:
        s = self.settings
        lang = s.default_language
        u = message.from_user
        if u is None or u.is_bot:
            return
        chat_id = message.chat.id

        if not self.rate_limiter.hit(u.id):
            await self.pipeline.send_html(
                chat_id,
                t("errors.chat_rate_limited", lang, limit=s.rate_limit_per_hour),
                reply_to=message.message_id,
            )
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

        now_local = utcnow().replace(tzinfo=UTC).astimezone(s.tz)
        async with self.db.session() as session:
            user = await repo.get_user(session, u.id)
            totals = await stats.daily_totals(session, u.id, now_local.date(), s.tz)
            profile = profile_payload(user, await repo.weights(session, u.id))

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
                "meals_logged": totals.meals,
            },
            profile=profile,
        )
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
