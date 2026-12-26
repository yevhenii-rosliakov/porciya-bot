"""Usage limits kept in the database, so a restart or crash loop doesn't reset them.

* per user and kind ("meal" or "chat"): at most ``per_hour`` in a sliding hour;
* for the whole bot: at most ``daily_cap`` paid analyses (every kind together) per local
  calendar day, a guard against runaway API spend (0 turns it off).

A use is taken before the work starts, so parallel requests can't slip past a limit, and
given back if the work fails through no fault of the user.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select

from .clock import DayClock
from .db.models import UsageEvent, utcnow
from .db.repo import Database

log = logging.getLogger(__name__)

# Events older than this are deleted (they no longer count toward any limit).
KEEP_EVENTS = timedelta(days=2)


# A re-analysis of a meal after a follow-up photo.
REVISION = "meal_rev"
# The comment under the weekly recap.
RECAP = "recap"
# Paid calls nobody should be limited for: they count toward the daily cap only.
CAP_ONLY_KINDS = frozenset({REVISION, RECAP})


class Verdict(StrEnum):
    OK = "ok"
    USER_LIMIT = "user_limit"
    DAILY_CAP = "daily_cap"


class Quota:
    def __init__(
        self,
        db: Database,
        *,
        per_hour: int,
        daily_cap: int = 0,
        tz: ZoneInfo | None = None,
        clock=utcnow,
    ) -> None:
        self.db = db
        self.per_hour = per_hour
        self.daily_cap = daily_cap
        # The cap is per calendar day: it guards the API bill, not anyone's meals.
        self.calendar = DayClock(tz or ZoneInfo("UTC"))
        self._clock = clock
        self._pruned_on: datetime | None = None

    async def take(self, user_id: int, chat_id: int, kind: str) -> Verdict:
        """Record one use of ``kind`` by the user, unless a limit is reached (then nothing
        is recorded). ``CAP_ONLY_KINDS`` skip the user's hourly limit."""
        now = self._clock()
        async with self.db.session() as session:
            if kind not in CAP_ONLY_KINDS:
                used = await session.scalar(
                    select(func.count()).where(
                        UsageEvent.user_id == user_id,
                        UsageEvent.kind == kind,
                        UsageEvent.created_at > now - timedelta(hours=1),
                    )
                )
                if (used or 0) >= self.per_hour:
                    return Verdict.USER_LIMIT
            if self.daily_cap:
                start, end = self.calendar.bounds(self.calendar.day_of(now))
                total = await session.scalar(
                    select(func.count()).where(
                        UsageEvent.created_at >= start, UsageEvent.created_at < end
                    )
                )
                if (total or 0) >= self.daily_cap:
                    log.warning("daily analysis cap reached", extra={"cap": self.daily_cap})
                    return Verdict.DAILY_CAP
            session.add(UsageEvent(user_id=user_id, chat_id=chat_id, kind=kind, created_at=now))
            if self._pruned_on is None or now - self._pruned_on > timedelta(hours=6):
                await session.execute(
                    delete(UsageEvent).where(UsageEvent.created_at < now - KEEP_EVENTS)
                )
                self._pruned_on = now
            await session.commit()
        return Verdict.OK

    async def give_back(self, user_id: int, chat_id: int, kind: str) -> None:
        """Undo the latest ``take`` of this kind: the analysis failed, nobody got anything."""
        async with self.db.session() as session:
            event = await session.scalar(
                select(UsageEvent)
                .where(
                    UsageEvent.user_id == user_id,
                    UsageEvent.chat_id == chat_id,
                    UsageEvent.kind == kind,
                )
                .order_by(UsageEvent.id.desc())
                .limit(1)
            )
            if event is not None:
                await session.delete(event)
                await session.commit()
