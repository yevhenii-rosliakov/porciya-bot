"""Posts the bot makes on its own: the evening digest and the weekly recap.

A plain asyncio loop: the bot always runs as one replica. What was handled last is stored
per chat, so a restart doesn't repeat a post, and one that was due while the bot was down
goes out when it's back, as long as that day isn't over.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from .analyzer import Analyzer, AnalyzerError
from .changelog import SendFn
from .config import WEEKDAYS, Settings
from .db import repo, stats
from .db.models import NO_USER, User, utcnow
from .db.repo import Database
from .formatting import DigestRow, esc, format_digest, format_top
from .i18n import t
from .leaderboard import DAYS, Standing, leaderboard
from .maintenance import day_targets
from .ratelimit import RECAP, Quota, Verdict
from .usage import attributed_to

log = logging.getLogger(__name__)

DIGEST_POST, RECAP_POST = "digest", "recap"
TICK_SECONDS = 60
# A chat that can't be posted to (the bot was removed, Telegram is down) is tried this many
# times a day, a tick apart.
MAX_ATTEMPTS = 10


class Scheduler:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        analyzer: Analyzer,
        quota: Quota,
        send: SendFn,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.db = db
        self.settings = settings
        self.analyzer = analyzer
        self.quota = quota
        self._send = send
        self._clock = clock
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # Written but not delivered yet, so a retry doesn't pay for the comment again.
        self._drafts: dict[tuple[int, str, date], str] = {}
        self._attempts: dict[tuple[int, str, date], int] = {}

    # ------------------------------------------------------------------ the loop

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def aclose(self, grace: float) -> None:
        """Stop, letting a post in progress finish: cut off between sending and recording
        it, the bot would post it again after the restart."""
        self._stop.set()
        if self._task is None:
            return
        await asyncio.wait([self._task], timeout=grace)
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_SECONDS)

    def due(self, now: datetime) -> tuple[str, date] | None:
        """The post whose time has come today, whether or not it was already made."""
        s = self.settings
        day = s.clock.day_of(now)
        if now < s.clock.at(day, time(s.evening_digest_hour)):
            return None
        if s.weekly_recap_enabled and WEEKDAYS[day.weekday()] == s.weekly_recap_weekday:
            return RECAP_POST, day
        return (DIGEST_POST, day) if s.evening_digest_enabled else None

    async def tick(self) -> None:
        now = self._clock()
        due = self.due(now)
        if due is None:
            return
        kind, day = due
        for chat_id in self.settings.allowed_chat_ids:
            if self._stop.is_set():
                return
            try:
                await self._post(chat_id, kind, day, now)
            except Exception:
                log.exception("scheduled post failed", extra={"chat_id": chat_id, "kind": kind})

    async def _post(self, chat_id: int, kind: str, day: date, now: datetime) -> None:
        key = (chat_id, kind, day)
        if self._attempts.get(key, 0) >= MAX_ATTEMPTS:
            return
        async with self.db.session() as session:
            last = await repo.last_scheduled_day(session, chat_id, kind)
        if last is not None and last >= day:
            return
        text = self._drafts.get(key)
        if text is None:
            write = self._recap if kind == RECAP_POST else self._digest
            text = await write(chat_id, now)
        if text is not None:
            self._attempts[key] = self._attempts.get(key, 0) + 1
            if await self._send(chat_id, text) is None:
                self._drafts[key] = text
                log.warning("scheduled post not delivered", extra={"chat_id": chat_id})
                return
        # Recorded with nothing to post too: a meal logged later tonight doesn't trigger it.
        async with self.db.session() as session:
            await repo.set_scheduled_day(session, chat_id, kind, day)
            await session.commit()
        self._drafts.pop(key, None)
        self._attempts.pop(key, None)
        log.info("scheduled post", extra={"chat_id": chat_id, "kind": kind, "sent": bool(text)})

    # ------------------------------------------------------------------ the posts

    async def _digest(self, chat_id: int, now: datetime) -> str | None:
        """A line per person who logged something here today; None if nobody did."""
        lang = self.settings.default_language
        async with self.db.session() as session:
            rows = [
                await self._digest_row(session, user, now)
                for user in await self._people_today(session, chat_id, now)
            ]
        if not rows:
            return None
        day = self.settings.clock.day_of(now)
        return format_digest(sorted(rows, key=lambda r: r.name), day, lang)

    async def _people_today(self, session: AsyncSession, chat_id: int, now: datetime) -> list[User]:
        """Those with an entry here since their own day started."""
        people = []
        logged = await repo.logged_in_chat(session, chat_id, now - timedelta(days=2))
        for user_id, newest in logged.items():
            user = await repo.get_user(session, user_id)
            if user is None or not user.reminders:
                continue
            clock = self.settings.clock_for(user.timezone)
            if newest >= clock.start(clock.day_of(now)):
                people.append(user)
        return people

    async def _digest_row(self, session: AsyncSession, user: User, now: datetime) -> DigestRow:
        """The same numbers the person's /today shows."""
        clock = self.settings.clock_for(user.timezone)
        today = clock.day_of(now)
        totals = await stats.daily_totals(session, user.id, today, clock)
        target = await day_targets(
            session,
            user,
            await repo.weights(session, user.id),
            today,
            clock,
            totals.burned_kcal,
            eatback=self.settings.workout_eatback,
        )
        return DigestRow(user.first_name, totals, target)

    async def _recap(self, chat_id: int, now: datetime) -> str | None:
        """The leaderboard, who hasn't weighed in lately, and a comment by Claude."""
        lang = self.settings.default_language
        async with self.db.session() as session:
            standings = await leaderboard(session, chat_id, now, self.settings, reminded_only=True)
            stale = []
            for s in standings:
                entries = await repo.weights(session, s.user_id)
                if entries and entries[-1].recorded_at < now - timedelta(days=DAYS):
                    stale.append(s.name)
        if not standings:
            return None
        blocks = [format_top(standings, lang)]
        if stale:
            blocks.append(t("recap.stale_weight", lang, names=esc(", ".join(stale))))
        comment = await self._comment(chat_id, standings, lang)
        if comment:
            blocks.append(comment)
        return "\n\n".join(blocks)

    async def _comment(self, chat_id: int, standings: list[Standing], lang: str) -> str | None:
        """None when the daily cap is used up or the call fails: the table goes out alone."""
        if await self.quota.take(NO_USER, chat_id, RECAP) is not Verdict.OK:
            return None
        table = [
            {
                "name": s.name,
                "complete_days": s.complete_days,
                "days_with_protein_target_hit": s.protein_days,
                "average_meal_score": s.avg_score,
                "junk_meals": s.junk_meals,
                "workouts": s.workouts,
            }
            for s in standings
        ]
        try:
            with attributed_to(NO_USER, chat_id):
                return await self.analyzer.recap(table, t("language_name", lang))
        except AnalyzerError as e:
            log.error("recap comment failed", extra={"chat_id": chat_id, "err": str(e)})
            await self.quota.give_back(NO_USER, chat_id, RECAP)
            return None
