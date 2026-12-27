"""Who each Claude call was made for, and storing its tokens and cost for the admin reports.

The code that knows the person wraps its work in ``attributed_to``; ``LLMClient`` hands every
call to a ``UsageRecorder``, which reads the person from there. That way the analyzer's
methods don't need to pass a user id along.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .db.models import NO_USER, LLMCall, utcnow
from .db.repo import Database
from .pricing import cost_usd

log = logging.getLogger(__name__)

_caller: ContextVar[tuple[int, int | None, str | None]] = ContextVar(
    "llm_caller", default=(NO_USER, None, None)
)


@contextmanager
def attributed_to(
    user_id: int, chat_id: int | None, first_name: str | None = None, username: str | None = None
) -> Iterator[None]:
    """Claude calls made inside are counted as this user's (``NO_USER``: the bot's own)."""
    # split(): a name may contain line breaks, which would tear up the report's table.
    name = " ".join([*(first_name or "").split(), *([f"@{username}"] if username else [])])
    token = _caller.set((user_id, chat_id, name or None))
    try:
        yield
    finally:
        _caller.reset(token)


@dataclass(frozen=True)
class Attempt:
    """One model's go at a request, billed on its own."""

    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0


def attempts(usage: Any, *, requested: str, served_by: str) -> list[Attempt]:
    """Every attempt behind a response. After a server-side fallback the top-level counts
    cover only the model that answered; ``iterations`` lists the one that declined too."""
    parts = [
        i
        for i in getattr(usage, "iterations", None) or []
        if getattr(i, "type", "") in ("message", "fallback_message")
    ]
    if len(parts) < 2:
        return [_attempt(usage, served_by)]
    return [_attempt(p, getattr(p, "model", None) or requested) for p in parts]


def _attempt(counts: Any, model: str) -> Attempt:
    return Attempt(
        model=model,
        input_tokens=getattr(counts, "input_tokens", None) or 0,
        output_tokens=getattr(counts, "output_tokens", None) or 0,
        cache_read=getattr(counts, "cache_read_input_tokens", None) or 0,
        cache_write=getattr(counts, "cache_creation_input_tokens", None) or 0,
    )


class UsageRecorder:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def record(self, task: str, made: list[Attempt]) -> None:
        await self._store(
            [
                LLMCall(
                    task=task,
                    model=a.model,
                    input_tokens=a.input_tokens,
                    output_tokens=a.output_tokens,
                    cache_read_tokens=a.cache_read,
                    cache_write_tokens=a.cache_write,
                    cost_usd=cost_usd(
                        a.model,
                        input_tokens=a.input_tokens,
                        output_tokens=a.output_tokens,
                        cache_read=a.cache_read,
                        cache_write=a.cache_write,
                    ),
                )
                for a in made
            ]
        )

    async def record_failure(self, task: str, model: str, error: str) -> None:
        await self._store([LLMCall(task=task, model=model, cost_usd=0.0, error=error[:64])])

    async def _store(self, rows: list[LLMCall]) -> None:
        """Never raises: bookkeeping must not cost anyone the answer already paid for."""
        user_id, chat_id, name = _caller.get()
        now = utcnow()
        try:
            async with self.db.session() as session:
                for row in rows:
                    row.user_id, row.user_name = user_id, name
                    row.chat_id, row.created_at = chat_id, now
                    session.add(row)
                await session.commit()
        except Exception:
            log.warning("claude usage not stored", exc_info=True)
