from __future__ import annotations

import re
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import create_engine

from porciya_bot import i18n
from porciya_bot.db.models import Base
from porciya_bot.main import BOT_COMMANDS
from porciya_bot.migrate import upgrade_to_head
from porciya_bot.split import message_length

from .conftest import ROOT, make_settings


def test_settings_defaults_and_parsing(tmp_path) -> None:
    s = make_settings(tmp_path, allowed_chat_ids="-100, -5325")
    assert (s.model_classify, s.model_review) == ("claude-haiku-5-5", "claude-sonnet-5-5")
    assert s.max_tokens == 2000
    assert s.allowed_chat_ids == [-100, -5325]
    assert (s.meal_window_seconds, s.debounce_seconds, s.rate_limit_per_hour) == (60, 5, 20)
    with pytest.raises(ValidationError):
        make_settings(tmp_path, timezone="Mars/Olympus")


def test_i18n_formatting_and_variants() -> None:
    assert "1234" in i18n.t("chatid", "uk", chat_id=1234)
    assert i18n.t("does.not.exist") == "does.not.exist"
    assert len(i18n.variants("errors.api")) >= 2


def test_all_used_i18n_keys_exist() -> None:
    pattern = re.compile(r"""\bt\(\s*f?["']([a-z_.{}]+)["']""")
    keys: set[str] = set()
    for path in (ROOT / "src").rglob("*.py"):
        keys |= set(pattern.findall(path.read_text(encoding="utf-8")))
    placeholders = {
        "{field}": ("activity", "about", "height_cm", "sex"),
        "{user.sex}": ("male", "female"),
        "{direction}": ("lost", "gained", "same"),
        "{c}": tuple(BOT_COMMANDS),
        "{target.goal}": ("lose", "gain", "maintain"),
    }
    expanded: set[str] = set()
    for key in keys:
        for ph, values in placeholders.items():
            if ph in key:
                expanded |= {key.replace(ph, v) for v in values}
                break
        else:
            expanded.add(key)
    missing = sorted(k for k in expanded if i18n.raw(k, "uk") is None)
    assert not missing, missing


def _leaf_keys(node: object, prefix: str = "") -> set[str]:
    if isinstance(node, dict):
        out: set[str] = set()
        for k, v in node.items():
            out |= _leaf_keys(v, f"{prefix}{k}.")
        return out
    return {prefix.rstrip(".")}


def test_english_locale_has_every_key() -> None:
    import yaml

    uk = yaml.safe_load((ROOT / "locales" / "uk.yaml").read_text(encoding="utf-8"))
    en = yaml.safe_load((ROOT / "locales" / "en.yaml").read_text(encoding="utf-8"))
    assert _leaf_keys(uk) - _leaf_keys(en) == set()
    assert _leaf_keys(en) - _leaf_keys(uk) == set()
    assert i18n.t("today.target_left", "en", target=2000, left=500).endswith("500</b> left")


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


def test_help_fits_in_one_telegram_message() -> None:
    for lang in i18n.available_languages():
        assert message_length(i18n.t("help.text", lang)) <= 4096


async def test_async_engine_sets_pragmas(db) -> None:
    from sqlalchemy import text

    async with db.engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA foreign_keys"))).scalar() == 1
