"""Online SQLite backup (same mechanism as the sqlite3 CLI's `.backup`).

Usage: python -m porciya_bot.backup --source /data/porciya.db --dest-dir /backup [--keep 14]
       [--verify-restore]

``--verify-restore`` restores the new backup into a scratch copy and runs the app's
migrations on it, so a backup that couldn't actually be restored fails the job.
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path


def backup(source: Path, dest_dir: Path, keep: int) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = dest_dir / f"porciya-{stamp}.db"
    if not source.exists():
        raise FileNotFoundError(source)
    src = sqlite3.connect(source)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
            ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise RuntimeError(f"integrity_check failed: {ok}")
        finally:
            dst.close()
    finally:
        src.close()
    if keep > 0:
        for old in sorted(dest_dir.glob("porciya-*.db"))[:-keep]:
            old.unlink(missing_ok=True)
    return dest


def verify_restore(backup_file: Path, migrations_dir: Path) -> None:
    """Restore ``backup_file`` into a scratch copy, migrate it to head and check it.

    Raises if any step fails. The backup itself is never modified."""
    from .migrate import upgrade_to_head  # alembic is only needed for this check

    with tempfile.TemporaryDirectory(prefix="porciya-restore-") as tmp:
        restored = Path(tmp) / "restored.db"
        shutil.copyfile(backup_file, restored)
        upgrade_to_head(migrations_dir, f"sqlite:///{restored}")
        conn = sqlite3.connect(restored)
        try:
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise RuntimeError(f"integrity_check after restore failed: {ok}")
            # The tables the bot reads on every message must be there and readable.
            for table in ("users", "meals", "activities", "weights"):
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()
        finally:
            conn.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, default=Path("/data/porciya.db"))
    p.add_argument("--dest-dir", type=Path, required=True)
    p.add_argument("--keep", type=int, default=14, help="backups to keep (0 = all)")
    p.add_argument(
        "--verify-restore",
        action="store_true",
        help="restore the backup into a scratch copy and run migrations on it",
    )
    p.add_argument("--migrations-dir", type=Path, default=None)
    args = p.parse_args(argv)
    dest = backup(args.source, args.dest_dir, args.keep)
    if args.verify_restore:
        from .config import _default_resources_dir

        verify_restore(dest, args.migrations_dir or _default_resources_dir() / "migrations")
        print(f"restore verified: {dest}")
    print(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
