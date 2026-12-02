"""Run Alembic migrations programmatically."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config


def upgrade_to_head(migrations_dir: Path, sync_db_url: str) -> None:
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir))
    cfg.set_main_option("sqlalchemy.url", sync_db_url)
    command.upgrade(cfg, "head")
    if sync_db_url.startswith("sqlite:///"):
        enable_wal(Path(sync_db_url.removeprefix("sqlite:///")))


def enable_wal(db_path: Path) -> None:
    """WAL is persistent in the DB file; set it once right after migrations."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    finally:
        conn.close()
