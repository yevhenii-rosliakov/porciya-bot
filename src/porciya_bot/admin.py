"""Admin reports: who uses the bot, how many tokens, what it costs, what fails.

The same plain-text tables are sent by the bot (``/admin``, see handlers/admin.py) and
printed in the container:

    porciya-admin                   # today, 7 and 30 days
    porciya-admin users --days 30   # per person

They are for whoever runs the bot, so like the logs they are in English only.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .clock import DayClock
from .config import Settings
from .db.models import NO_USER, LLMCall, UsageEvent, utcnow
from .db.repo import Database

DEFAULT_DAYS, MAX_DAYS = 7, 365
NAME_WIDTH = 12  # keeps a row narrow enough for a phone

# Failed calls are stored too (without tokens), so successes are counted separately.
_CALLS = func.sum(case((LLMCall.error.is_(None), 1), else_=0))
_FAILED = func.count(LLMCall.error)
_INPUT = func.sum(LLMCall.input_tokens + LLMCall.cache_read_tokens + LLMCall.cache_write_tokens)
_OUTPUT = func.sum(LLMCall.output_tokens)
_COST = func.sum(LLMCall.cost_usd)


def fmt_tokens(n: int | None) -> str:
    n = n or 0
    if n < 1000:
        return str(n)
    return f"{n / 1000:.1f}k" if n < 999_950 else f"{n / 1_000_000:.2f}M"


def fmt_usd(usd: float | None) -> str:
    return f"${usd or 0:.2f}" if not usd or usd >= 0.01 else "<$0.01"


def table(headers: list[str], rows: list[list[str]]) -> str:
    """Aligned columns: the first to the left, the numbers to the right."""
    lines = [headers, *rows]
    widths = [max(len(line[i]) for line in lines) for i in range(len(headers))]
    return "\n".join(
        " ".join(
            cell.ljust(w) if i == 0 else cell.rjust(w)
            for i, (cell, w) in enumerate(zip(line, widths, strict=True))
        ).rstrip()
        for line in lines
    )


def _calendar(settings: Settings) -> DayClock:
    # Calendar days, like DAILY_ANALYSIS_CAP: this is about the API bill, not about meals.
    return DayClock(settings.tz)


def _since(settings: Settings, now: datetime, days: int) -> datetime:
    """The start of a period of ``days`` calendar days, today included."""
    calendar = _calendar(settings)
    return calendar.start(calendar.day_of(now) - timedelta(days=days - 1))


def _title(what: str, days: int) -> str:
    return f"{what}, " + ("today" if days == 1 else f"last {days} days")


async def _unpriced_note(session: AsyncSession, since: datetime) -> str:
    rows = await session.execute(
        select(LLMCall.model, func.count())
        .where(LLMCall.created_at >= since, LLMCall.cost_usd.is_(None))
        .group_by(LLMCall.model)
        .order_by(LLMCall.model)
    )
    missing = ", ".join(f"{model} ({n} calls)" for model, n in rows)
    return f"\n\nNot in the cost, no price in pricing.py: {missing}" if missing else ""


async def summary_report(session: AsyncSession, settings: Settings, now: datetime, _: int) -> str:
    rows = []
    for label, days in (("today", 1), ("7 days", 7), ("30 days", 30)):
        since = _since(settings, now, days)
        calls, failed, cost, people = (
            await session.execute(
                select(
                    _CALLS,
                    _FAILED,
                    _COST,
                    func.count(func.distinct(func.nullif(LLMCall.user_id, NO_USER))),
                ).where(LLMCall.created_at >= since)
            )
        ).one()
        rows.append([label, str(people), str(calls or 0), str(failed), fmt_usd(cost)])
    used = await session.scalar(
        select(func.count(UsageEvent.id)).where(UsageEvent.created_at >= _since(settings, now, 1))
    )
    first = await session.scalar(select(func.min(LLMCall.created_at)))
    cap = settings.daily_analysis_cap or "no cap"
    text = "Claude usage\n\n" + table(["", "users", "calls", "failed", "cost"], rows)
    text += f"\n\nAnalyses today: {used} of {cap}"
    if first is not None:
        text += f"\nCounting since {_calendar(settings).local(first):%Y-%m-%d}"
    return text + await _unpriced_note(session, _since(settings, now, 30))


async def users_report(session: AsyncSession, settings: Settings, now: datetime, days: int) -> str:
    since = _since(settings, now, days)
    found = await session.execute(
        select(LLMCall.user_id, _CALLS, _INPUT, _OUTPUT, _COST)
        .where(LLMCall.created_at >= since)
        .group_by(LLMCall.user_id)
        .order_by(func.coalesce(_COST, 0).desc(), _INPUT.desc())
    )
    names = await _names(session)
    rows, people, totals = [], [], [0, 0, 0, 0.0]
    for user_id, calls, tokens_in, tokens_out, cost in found:
        name = names.get(user_id)
        who = "(no user)" if user_id == NO_USER else name or str(user_id)
        if user_id != NO_USER:
            people.append(f"{user_id} {name or ''}".rstrip())
        values = (calls, tokens_in, tokens_out, cost or 0)
        rows.append([who[:NAME_WIDTH], *_usage_cells(*values)])
        totals = [a + b for a, b in zip(totals, values, strict=True)]
    title = _title("Usage per person", days)
    if not rows:
        return f"{title}\n\nNo Claude calls."
    rows.append(["total", *_usage_cells(*totals)])
    text = f"{title}\n\n" + table(["", "calls", "in", "out", "cost"], rows)
    if people:  # below the table: with IDs in it, a row would not fit on a phone
        text += "\n\nTelegram IDs\n" + "\n".join(people)
    return text + await _unpriced_note(session, since)


async def _names(session: AsyncSession) -> dict[int, str]:
    """Each person's name as of their latest call; it outlives /forgetme."""
    latest = (
        select(func.max(LLMCall.id)).where(LLMCall.user_name.is_not(None)).group_by(LLMCall.user_id)
    )
    found = await session.execute(
        select(LLMCall.user_id, LLMCall.user_name).where(LLMCall.id.in_(latest))
    )
    return {user_id: name for user_id, name in found}


def _usage_cells(calls: int, tokens_in: int, tokens_out: int, cost: float) -> list[str]:
    return [str(calls), fmt_tokens(tokens_in), fmt_tokens(tokens_out), fmt_usd(cost)]


async def tasks_report(session: AsyncSession, settings: Settings, now: datetime, days: int) -> str:
    since = _since(settings, now, days)
    found = await session.execute(
        select(LLMCall.model, LLMCall.task, _CALLS, _INPUT, _OUTPUT, _COST)
        .where(LLMCall.created_at >= since, LLMCall.error.is_(None))
        .group_by(LLMCall.model, LLMCall.task)
        .order_by(LLMCall.model, func.coalesce(_COST, 0).desc())
    )
    by_model: dict[str, list[list[str]]] = {}
    for model, task, *usage in found:
        by_model.setdefault(model, []).append([task, *_usage_cells(*usage)])
    title = _title("Usage per model and task", days)
    if not by_model:
        return f"{title}\n\nNo Claude calls."
    blocks = [
        f"{model}\n" + table(["", "calls", "in", "out", "cost"], rows)
        for model, rows in by_model.items()
    ]
    return "\n\n".join([title, *blocks]) + await _unpriced_note(session, since)


async def days_report(session: AsyncSession, settings: Settings, now: datetime, days: int) -> str:
    since, calendar = _since(settings, now, days), _calendar(settings)
    found = await session.execute(
        select(
            LLMCall.created_at,
            LLMCall.input_tokens + LLMCall.cache_read_tokens + LLMCall.cache_write_tokens,
            LLMCall.output_tokens,
            LLMCall.cost_usd,
        )
        .where(LLMCall.created_at >= since, LLMCall.error.is_(None))
        .order_by(LLMCall.created_at.desc())
    )
    by_day: dict[str, list] = {}
    for at, tokens_in, tokens_out, cost in found:
        day = by_day.setdefault(f"{calendar.day_of(at):%Y-%m-%d}", [0, 0, 0, 0.0])
        for i, value in enumerate((1, tokens_in, tokens_out, cost or 0)):
            day[i] += value
    title = _title("Usage per day", days)
    if not by_day:
        return f"{title}\n\nNo Claude calls."
    rows = [[day, *_usage_cells(*usage)] for day, usage in by_day.items()]
    text = f"{title}\n\n" + table(["", "calls", "in", "out", "cost"], rows)
    return text + await _unpriced_note(session, since)


async def errors_report(session: AsyncSession, settings: Settings, now: datetime, days: int) -> str:
    found = await session.execute(
        select(LLMCall.error, LLMCall.task, func.count(), func.max(LLMCall.created_at))
        .where(LLMCall.created_at >= _since(settings, now, days), LLMCall.error.is_not(None))
        .group_by(LLMCall.error, LLMCall.task)
        .order_by(func.count().desc())
    )
    calendar = _calendar(settings)
    lines = [
        f"{n}x {task}: {error} (last {calendar.local(last):%m-%d %H:%M})"
        for error, task, n, last in found
    ]
    return "\n\n".join([_title("Failed Claude calls", days), "\n".join(lines) or "None."])


type Report = Callable[[AsyncSession, Settings, datetime, int], Awaitable[str]]

REPORTS: dict[str, tuple[Report, str]] = {
    "summary": (summary_report, "today, 7 and 30 days: people, calls, failures, cost"),
    "users": (users_report, "tokens and cost per person"),
    "tasks": (tasks_report, "tokens and cost per model and task"),
    "days": (days_report, "tokens and cost per day"),
    "errors": (errors_report, "failed Claude calls"),
}


def parse_days(raw: str) -> int:
    """Raises ValueError for anything but a whole number of days in range."""
    days = int(raw)
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be 1 to {MAX_DAYS}")
    return days


async def build_report(
    db: Database, settings: Settings, name: str, days: int = DEFAULT_DAYS
) -> str:
    async with db.session() as session:
        return await REPORTS[name][0](session, settings, utcnow(), days)


async def _print_report(settings: Settings, name: str, days: int) -> None:
    db = Database(settings.db_url)
    try:
        print(await build_report(db, settings, name, days))
    finally:
        await db.dispose()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="porciya-admin",
        description="Reports on who uses the bot and what the Claude calls cost.",
        epilog="\n".join(f"  {name:8} {about}" for name, (_, about) in REPORTS.items()),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("report", nargs="?", choices=list(REPORTS), default="summary")
    p.add_argument(
        "--days",
        type=parse_days,
        default=DEFAULT_DAYS,
        help=f"calendar days, today included (default {DEFAULT_DAYS}; summary ignores it)",
    )
    args = p.parse_args(argv)
    settings = Settings()  # type: ignore[call-arg]
    if not settings.db_path.exists():  # SQLite would create an empty one
        print(f"no database at {settings.db_path}", file=sys.stderr)
        return 1
    asyncio.run(_print_report(settings, args.report, args.days))
    return 0


if __name__ == "__main__":
    sys.exit(main())
