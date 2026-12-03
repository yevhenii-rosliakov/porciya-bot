"""Post "what's new" to each allowed group once per release.

``changelog.yaml`` lists releases newest first. On startup the bot compares the newest
version with the one it last announced in each chat (stored in the DB) and posts the notes
for every release the chat hasn't seen. A plain restart finds nothing new and stays quiet.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from .db import repo
from .db.repo import Database
from .i18n import t

log = logging.getLogger(__name__)

# How many missed releases to list at most if a chat skipped several updates.
MAX_RELEASES_PER_POST = 5


@dataclass(frozen=True)
class Release:
    version: str
    notes: str


def load_changelog(path: Path) -> list[Release]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or []
    return [Release(str(r["version"]), str(r["notes"]).strip()) for r in data]


def unseen(releases: list[Release], announced: str | None) -> list[Release]:
    """Releases newer than ``announced``. Unknown or missing -> only the newest one."""
    if not releases:
        return []
    for i, r in enumerate(releases):
        if r.version == announced:
            return releases[:i][:MAX_RELEASES_PER_POST]
    return releases[:1]


def render(releases: list[Release], lang: str) -> str:
    blocks = [f"{t('whatsnew.header', lang, version=r.version)}\n{r.notes}" for r in releases]
    return "\n\n".join(blocks)


SendFn = Callable[[int, str], Awaitable[int | None]]


async def announce(
    send: SendFn, db: Database, chat_ids: list[int], releases: list[Release], lang: str
) -> None:
    if not releases:
        return
    latest = releases[0].version
    for chat_id in chat_ids:
        async with db.session() as session:
            todo = unseen(releases, await repo.announced_version(session, chat_id))
        if not todo:
            continue
        if await send(chat_id, render(todo, lang)) is None:
            # Not stored, so it's retried on the next start.
            log.warning("whats-new not delivered", extra={"chat_id": chat_id})
            continue
        async with db.session() as session:
            await repo.set_announced_version(session, chat_id, latest)
            await session.commit()
        log.info("whats-new posted", extra={"chat_id": chat_id, "version": latest})
