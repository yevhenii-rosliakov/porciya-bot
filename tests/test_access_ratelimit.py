from __future__ import annotations

from porciya_bot.access import _command, is_chat_allowed
from porciya_bot.ratelimit import RateLimiter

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


def test_rate_limiter_sliding_window() -> None:
    now = [0.0]
    rl = RateLimiter(3, 3600, clock=lambda: now[0])
    assert [rl.hit(1) for _ in range(4)] == [True, True, True, False]
    assert rl.hit(2) is True  # per user
    now[0] = 3599
    assert rl.hit(1) is False
    now[0] = 3600
    assert rl.hit(1) is True
