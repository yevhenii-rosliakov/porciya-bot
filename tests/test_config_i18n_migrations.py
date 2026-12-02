from __future__ import annotations

import re
from datetime import time
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import create_engine

from porciya_bot import i18n
from porciya_bot.db.models import Base
from porciya_bot.migrate import upgrade_to_head

from .conftest import ROOT, make_settings


def test_settings_defaults_and_parsing(tmp_path) -> None:
    s = make_settings(tmp_path, reminder_time="21:30", recap_day="Sunday")
    assert s.anthropic_model == "claude-sonnet-5-5"
    assert s.max_tokens == 800
    assert s.reminder_time == time(21, 30)
    assert s.recap_day == "sun"
    assert s.roast_default == "spicy"
    assert (s.meal_window_seconds, s.debounce_seconds, s.rate_limit_per_hour) == (60, 5, 20)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, timezone="Mars/Olympus")
    with pytest.raises(ValidationError):
        make_settings(tmp_path, roast_default="nuclear")


def test_i18n_formatting_and_variants() -> None:
    assert "2000" in i18n.t("goal.set", "uk", goal=2000)
    assert i18n.t("does.not.exist") == "does.not.exist"
    assert len(i18n.variants("reminder.templates")) >= 3
    assert all("{mentions}" in v for v in i18n.variants("reminder.templates"))
    assert i18n.t("roast.set.off") != "roast.set.off"  # 'off' must not become YAML false


def test_all_used_i18n_keys_exist() -> None:
    pattern = re.compile(r"""\bt\(\s*f?["']([a-z_.{}]+)["']""")
    keys: set[str] = set()
    for path in (ROOT / "src").rglob("*.py"):
        keys |= set(pattern.findall(path.read_text(encoding="utf-8")))
    expanded: set[str] = set()
    for key in keys:
        if "{a.macros_source}" in key:
            expanded |= {key.replace("{a.macros_source}", v) for v in ("screenshot", "estimate")}
        elif "{arg}" in key:
            expanded |= {key.replace("{arg}", v) for v in ("off", "soft", "spicy")}
        elif "{s.period}" in key or "{boards.period}" in key:
            expanded |= {"period.week", "period.month"}
        else:
            expanded.add(key)
    missing = sorted(k for k in expanded if i18n.raw(k, "uk") is None)
    assert not missing, missing


def test_migrations_match_models(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    upgrade_to_head(ROOT / "migrations", url)
    upgrade_to_head(ROOT / "migrations", url)  # idempotent
    engine = create_engine(url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []
    import sqlite3

    conn = sqlite3.connect(tmp_path / "m.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


async def test_async_engine_sets_pragmas(db) -> None:
    from sqlalchemy import text

    async with db.engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar() == 1
