from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from porciya_bot.access import _command, is_chat_allowed
from porciya_bot.ratelimit import Quota, Verdict

from .conftest import make_settings


def test_allowlist(tmp_path) -> None:
    s = make_settings(tmp_path, allowed_chat_ids="-100, -200", allow_private=False)
    assert s.allowed_chat_ids == [-100, -200]
    assert is_chat_allowed("supergroup", -100, s)
    assert is_chat_allowed("group", -200, s)
    assert not is_chat_allowed("supergroup", -300, s)
    assert not is_chat_allowed("private", 42, s)
    assert not is_chat_allowed("channel", -100, s)
    assert is_chat_allowed("private", 42, make_settings(tmp_path, allow_private=True))


def test_empty_allowlist(tmp_path) -> None:
    s = make_settings(tmp_path, allowed_chat_ids="")
    assert s.allowed_chat_ids == []
    assert not is_chat_allowed("group", -100, s)


def test_command_parsing() -> None:
    assert _command("/chatid@porciya_bot extra") == "/chatid"
    assert _command("hello") is None
    assert _command(None) is None


async def test_quota_sliding_hour_per_user_and_kind(db) -> None:
    now = [datetime(2026, 12, 12, 10, 0)]
    q = Quota(db, per_hour=3, clock=lambda: now[0])
    assert [await q.take(1, -100, "meal") for _ in range(4)] == [Verdict.OK] * 3 + [
        Verdict.USER_LIMIT
    ]
    assert await q.take(2, -100, "meal") is Verdict.OK  # per user
    assert await q.take(1, -100, "chat") is Verdict.OK  # per kind
    now[0] += timedelta(minutes=59)
    assert await q.take(1, -100, "meal") is Verdict.USER_LIMIT
    now[0] += timedelta(minutes=2)
    assert await q.take(1, -100, "meal") is Verdict.OK


async def test_quota_survives_a_restart(db) -> None:
    now = datetime(2026, 12, 12, 10, 0)
    assert await Quota(db, per_hour=1, clock=lambda: now).take(1, -100, "meal") is Verdict.OK
    # A new Quota (the bot restarted) still sees the earlier use.
    assert await Quota(db, per_hour=1, clock=lambda: now).take(1, -100, "meal") is (
        Verdict.USER_LIMIT
    )


async def test_quota_daily_cap_counts_everyone_and_resets_next_day(db) -> None:
    tz = ZoneInfo("Europe/Warsaw")
    now = [datetime(2026, 12, 12, 10, 0)]
    q = Quota(db, per_hour=10, daily_cap=2, tz=tz, clock=lambda: now[0])
    assert await q.take(1, -100, "meal") is Verdict.OK
    assert await q.take(2, -100, "chat") is Verdict.OK
    assert await q.take(3, -100, "meal") is Verdict.DAILY_CAP
    now[0] = datetime(2026, 12, 12, 23, 30)  # 00:30 next day in Warsaw
    assert await q.take(3, -100, "meal") is Verdict.OK
