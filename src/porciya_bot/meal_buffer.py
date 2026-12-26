"""Group incoming photos into meals.

Rules (per ``(chat_id, user_id)``):

* photos with the same ``media_group_id`` (a Telegram album) belong to one meal;
* separate photos sent within ``window`` seconds of the meal's first photo are merged;
* a meal is emitted ``debounce`` seconds after its last photo;
* at most ``max_images`` images per meal; extras are dropped.

If a photo arrives after a meal was already emitted but still inside the window (e.g. the
food photo first, the macros screenshot 20 s later), a *revision* of the same meal is emitted
with all images. The consumer re-analyses it and replaces the earlier result.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PhotoItem:
    file_id: str
    message_id: int
    media_type: str = "image/jpeg"
    media_group_id: str | None = None
    caption: str | None = None


@dataclass
class BufferedMeal:
    chat_id: int
    user_id: int
    first_name: str
    username: str | None
    items: list[PhotoItem]
    first_at: float
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    revision: int = 1
    # A meal described in words (/eat): no images, the description is in ``text``.
    text: str = ""
    text_message_id: int | None = None

    @classmethod
    def from_text(
        cls,
        *,
        chat_id: int,
        user_id: int,
        first_name: str,
        username: str | None,
        text: str,
        message_id: int,
    ) -> BufferedMeal:
        return cls(
            chat_id=chat_id,
            user_id=user_id,
            first_name=first_name,
            username=username,
            items=[],
            first_at=time.monotonic(),
            text=text,
            text_message_id=message_id,
        )

    @property
    def key(self) -> tuple[int, int]:
        return self.chat_id, self.user_id

    @property
    def first_message_id(self) -> int:
        if self.items:
            return self.items[0].message_id
        assert self.text_message_id is not None
        return self.text_message_id

    @property
    def message_ids(self) -> list[int]:
        ids = [i.message_id for i in self.items]
        if self.text_message_id is not None:
            ids.append(self.text_message_id)
        return ids

    @property
    def captions(self) -> list[str]:
        """The description or the photos' captions, without repeats."""
        seen: list[str] = [self.text.strip()] if self.text.strip() else []
        for i in self.items:
            c = (i.caption or "").strip()
            if c and c not in seen:
                seen.append(c)
        return seen

    @property
    def caption(self) -> str:
        return "\n".join(self.captions)

    def media_groups(self) -> set[str]:
        return {i.media_group_id for i in self.items if i.media_group_id}


OnReady = Callable[[BufferedMeal], Awaitable[None]]


class MealBuffer:
    def __init__(
        self,
        on_ready: OnReady,
        *,
        window: float = 60.0,
        debounce: float = 5.0,
        max_images: int = 4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._on_ready = on_ready
        self.window = window
        self.debounce = debounce
        self.max_images = max_images
        self._clock = clock
        self._pending: dict[tuple[int, int], BufferedMeal] = {}
        self._timers: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._recent: dict[tuple[int, int], BufferedMeal] = {}
        self._inflight: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ public API

    def add(
        self,
        chat_id: int,
        user_id: int,
        item: PhotoItem,
        *,
        first_name: str = "",
        username: str | None = None,
    ) -> BufferedMeal | None:
        """Add a photo. Returns the meal it was attached to (None if dropped)."""
        now = self._clock()
        key = (chat_id, user_id)
        self._prune(now)

        pending = self._pending.get(key)
        if pending is not None:
            if self._belongs(pending, item, now):
                if len(pending.items) >= self.max_images:
                    log.info("meal image limit reached, dropping photo", extra={"chat_id": chat_id})
                    return None
                pending.items.append(item)
                self._schedule(key, pending)
                return pending
            # Outside the window: emit what we have right away, start a new meal.
            self._cancel_timer(key)
            self._emit_now(self._pending.pop(key))

        recent = self._recent.get(key)
        if recent is not None and self._belongs(recent, item, now):
            if len(recent.items) >= self.max_images:
                log.info("meal image limit reached, dropping photo", extra={"chat_id": chat_id})
                return None
            meal = BufferedMeal(
                chat_id=chat_id,
                user_id=user_id,
                first_name=first_name or recent.first_name,
                username=username,
                items=[*recent.items, item],
                first_at=recent.first_at,
                token=recent.token,
                revision=recent.revision + 1,
            )
        else:
            meal = BufferedMeal(
                chat_id=chat_id,
                user_id=user_id,
                first_name=first_name,
                username=username,
                items=[item],
                first_at=now,
            )
        self._pending[key] = meal
        self._schedule(key, meal)
        return meal

    def pending_count(self) -> int:
        return len(self._pending)

    async def drain(self) -> None:
        """Wait until all scheduled meals have been emitted and processed (used in tests)."""
        while self._timers or self._inflight:
            await asyncio.gather(*self._timers.values(), *self._inflight, return_exceptions=True)

    async def aclose(self, grace: float = 60.0) -> None:
        """Shut down without losing meals: emit the ones still waiting for more photos and
        let everything in flight finish, for at most ``grace`` seconds."""
        deadline = time.monotonic() + grace
        while self._pending or self._inflight:
            for key in list(self._pending):
                self._cancel_timer(key)
                self._emit_now(self._pending.pop(key))
            left = deadline - time.monotonic()
            if left <= 0:
                break
            await asyncio.wait(self._inflight, timeout=left)
        unfinished = [*self._timers.values(), *self._inflight]
        if unfinished:
            log.warning("meals dropped on shutdown", extra={"count": len(self._inflight)})
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*unfinished, return_exceptions=True)
        self._timers.clear()
        self._inflight.clear()

    # ------------------------------------------------------------------ internals

    def _belongs(self, meal: BufferedMeal, item: PhotoItem, now: float) -> bool:
        if item.media_group_id and item.media_group_id in meal.media_groups():
            return True
        return now - meal.first_at <= self.window

    def _prune(self, now: float) -> None:
        for key in [k for k, m in self._recent.items() if now - m.first_at > self.window]:
            del self._recent[key]

    def _cancel_timer(self, key: tuple[int, int]) -> None:
        task = self._timers.pop(key, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _schedule(self, key: tuple[int, int], meal: BufferedMeal) -> None:
        self._cancel_timer(key)
        self._timers[key] = asyncio.create_task(self._fire_later(key, meal))

    async def _fire_later(self, key: tuple[int, int], meal: BufferedMeal) -> None:
        await asyncio.sleep(self.debounce)
        if self._pending.get(key) is not meal:
            return
        del self._pending[key]
        self._timers.pop(key, None)
        self._emit_now(meal)

    def _emit_now(self, meal: BufferedMeal) -> None:
        self._recent[meal.key] = meal
        task = asyncio.create_task(self._deliver(meal))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def _deliver(self, meal: BufferedMeal) -> None:
        try:
            await self._on_ready(meal)
        except Exception:
            log.exception("meal processing failed", extra={"chat_id": meal.chat_id})
