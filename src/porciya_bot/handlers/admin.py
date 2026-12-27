"""/admin: usage and cost reports for the people in ADMIN_USER_IDS."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from ..admin import DEFAULT_DAYS, REPORTS, build_report, parse_days
from ..config import Settings
from ..db.repo import Database
from ..formatting import esc
from ..split import split_html

USAGE = "\n".join(
    ["/admin [report] [days]", ""]
    + [f"/admin {name}: {about}" for name, (_, about) in REPORTS.items()]
    + ["", f"Without a number: {DEFAULT_DAYS} days. Example: /admin users 30"]
)


def build_router(settings: Settings, db: Database) -> Router:
    router = Router(name="admin")

    @router.message(Command("admin"))
    async def cmd_admin(message: Message, command: CommandObject) -> None:
        # Anyone else gets no answer at all, as for a command that doesn't exist.
        if message.from_user is None or message.from_user.id not in settings.admin_user_ids:
            return
        if message.chat.type != "private":
            await message.reply("Send me /admin in a private chat: the report names everyone.")
            return
        name, *rest = (command.args or "summary").lower().split()
        try:
            days = parse_days(rest[0]) if rest else DEFAULT_DAYS
        except ValueError:
            days = None
        if name not in REPORTS or days is None or len(rest) > 1:
            await message.reply(esc(USAGE))
            return
        report = await build_report(db, settings, name, days)
        for part in split_html(f"<pre>{esc(report)}</pre>"):
            await message.answer(part)

    return router
