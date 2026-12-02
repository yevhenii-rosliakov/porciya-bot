"""Online SQLite backup (same mechanism as the sqlite3 CLI's `.backup`).

Usage: python -m porciya_bot.backup --source /data/porciya.db --dest-dir /backup [--keep 14]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, default=Path("/data/porciya.db"))
    p.add_argument("--dest-dir", type=Path, required=True)
    p.add_argument("--keep", type=int, default=14, help="backups to keep (0 = all)")
    args = p.parse_args(argv)
    dest = backup(args.source, args.dest_dir, args.keep)
    print(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
