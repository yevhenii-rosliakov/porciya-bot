from __future__ import annotations

import asyncio

import yaml

from porciya_bot.main import HANDLERS_SHUTDOWN_SECONDS, MEALS_SHUTDOWN_SECONDS
from porciya_bot.meal_buffer import BufferedMeal, MealBuffer, PhotoItem

from .conftest import ROOT


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make_buffer(clock: Clock, *, window: float = 60, debounce: float = 0.02, max_images: int = 4):
    emitted: list[BufferedMeal] = []

    async def on_ready(meal: BufferedMeal) -> None:
        emitted.append(meal)

    buf = MealBuffer(on_ready, window=window, debounce=debounce, max_images=max_images, clock=clock)
    return buf, emitted


def photo(mid: int, group: str | None = None, caption: str | None = None) -> PhotoItem:
    return PhotoItem(file_id=f"f{mid}", message_id=mid, media_group_id=group, caption=caption)


async def test_album_is_one_meal() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock)
    buf.add(1, 10, photo(1, "g1", "обід"))
    buf.add(1, 10, photo(2, "g1"))
    buf.add(1, 10, photo(3, "g1"))
    await buf.drain()
    assert len(emitted) == 1
    assert emitted[0].message_ids == [1, 2, 3]
    assert emitted[0].caption == "обід"
    assert emitted[0].revision == 1


async def test_separate_messages_within_window_are_merged() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock)
    buf.add(1, 10, photo(1))
    clock.now = 3
    buf.add(1, 10, photo(2, caption="скрін"))
    await buf.drain()
    assert len(emitted) == 1
    assert emitted[0].message_ids == [1, 2]


async def test_late_photo_within_window_creates_revision() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock)
    buf.add(1, 10, photo(1))
    await buf.drain()
    clock.now = 30
    buf.add(1, 10, photo(2))
    await buf.drain()
    assert [m.revision for m in emitted] == [1, 2]
    assert emitted[1].token == emitted[0].token
    assert emitted[1].message_ids == [1, 2]


async def test_window_expiry_starts_new_meal() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock)
    buf.add(1, 10, photo(1))
    await buf.drain()
    clock.now = 61
    buf.add(1, 10, photo(2))
    await buf.drain()
    assert len(emitted) == 2
    assert emitted[1].revision == 1
    assert emitted[1].token != emitted[0].token
    assert emitted[1].message_ids == [2]


async def test_pending_meal_flushed_when_window_exceeded() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock, debounce=10)
    buf.add(1, 10, photo(1))
    clock.now = 61
    buf.add(1, 10, photo(2))  # first meal must be emitted immediately
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [m.message_ids for m in emitted] == [[1]]
    await buf.aclose()


async def test_aclose_emits_pending_and_waits_for_in_flight() -> None:
    done: list[list[int]] = []

    async def slow(meal: BufferedMeal) -> None:
        await asyncio.sleep(0.05)
        done.append(meal.message_ids)

    clock = Clock()
    buf = MealBuffer(slow, window=60, debounce=10, clock=clock)
    buf.add(1, 10, photo(1))
    clock.now = 61
    buf.add(1, 10, photo(2))  # meal 1 is in flight now, meal 2 waits for more photos
    buf.add(1, 20, photo(3))
    started = asyncio.get_running_loop().time()
    await buf.aclose(grace=5)
    assert sorted(done) == [[1], [2], [3]]
    assert asyncio.get_running_loop().time() - started < 1  # not the 10 s debounce
    assert buf.pending_count() == 0


async def test_aclose_gives_up_after_the_grace_period() -> None:
    cancelled = asyncio.Event()

    async def stuck(meal: BufferedMeal) -> None:
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    buf = MealBuffer(stuck, debounce=10)
    buf.add(1, 10, photo(1))
    await asyncio.wait_for(buf.aclose(grace=0.05), timeout=2)
    assert cancelled.is_set()


def test_shutdown_fits_in_the_pods_grace_period() -> None:
    chart = yaml.safe_load((ROOT / "charts/porciya-bot/values.yaml").read_text(encoding="utf-8"))
    needed = HANDLERS_SHUTDOWN_SECONDS + MEALS_SHUTDOWN_SECONDS
    assert chart["terminationGracePeriodSeconds"] >= needed + 10


async def test_concurrent_users_are_independent() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock)
    buf.add(1, 10, photo(1))
    buf.add(1, 20, photo(2))
    buf.add(2, 10, photo(3))  # same user, other chat
    buf.add(1, 10, photo(4))
    await buf.drain()
    by_key = {m.key: m.message_ids for m in emitted}
    assert by_key == {(1, 10): [1, 4], (1, 20): [2], (2, 10): [3]}


async def test_max_four_images() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock)
    for i in range(1, 7):
        buf.add(1, 10, photo(i, "album"))
    await buf.drain()
    assert len(emitted) == 1
    assert emitted[0].message_ids == [1, 2, 3, 4]


async def test_debounce_resets_on_each_photo() -> None:
    clock = Clock()
    buf, emitted = make_buffer(clock, debounce=0.05)
    buf.add(1, 10, photo(1))
    await asyncio.sleep(0.03)
    buf.add(1, 10, photo(2))
    await asyncio.sleep(0.03)
    assert emitted == []  # timer was reset
    await buf.drain()
    assert emitted[0].message_ids == [1, 2]
