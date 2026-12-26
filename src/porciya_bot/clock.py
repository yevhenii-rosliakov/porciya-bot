"""When a day starts and ends for a person.

Days are local to a timezone and start at ``start_hour`` instead of midnight, so a snack at
00:30 still belongs to the evening it ended. Datetimes in the DB are naive UTC.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class DayClock:
    tz: ZoneInfo
    start_hour: int = 0

    def local(self, utc: datetime) -> datetime:
        """A naive UTC moment as an aware local one."""
        return utc.replace(tzinfo=UTC).astimezone(self.tz)

    def start(self, day: date) -> datetime:
        """When ``day`` starts, as naive UTC (handles DST)."""
        local = datetime.combine(day, time(self.start_hour), tzinfo=self.tz)
        return local.astimezone(UTC).replace(tzinfo=None)

    def bounds(self, day: date) -> tuple[datetime, datetime]:
        """[start, end) of ``day``, as naive UTC."""
        return self.start(day), self.start(day + timedelta(days=1))

    def at(self, day: date, wall_time: time) -> datetime:
        """That time on the clock within ``day``, as naive UTC. An hour before
        ``start_hour`` is on the next calendar date: the end of ``day``."""
        if wall_time.hour < self.start_hour:
            day += timedelta(days=1)
        local = datetime.combine(day, wall_time, tzinfo=self.tz)
        return local.astimezone(UTC).replace(tzinfo=None)

    def day_of(self, utc: datetime) -> date:
        """The day a naive UTC moment belongs to: always the one whose ``bounds`` hold it."""
        day = self.local(utc).date()
        return day if utc >= self.start(day) else day - timedelta(days=1)
