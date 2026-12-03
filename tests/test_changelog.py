from __future__ import annotations

from porciya_bot.changelog import Release, announce, load_changelog, render, unseen

from .conftest import ROOT

R = [Release("3", "c"), Release("2", "b"), Release("1", "a")]


def test_shipped_changelog_parses() -> None:
    releases = load_changelog(ROOT / "changelog.yaml")
    assert releases and all(r.version and r.notes for r in releases)
    assert len({r.version for r in releases}) == len(releases)


def test_unseen() -> None:
    assert unseen(R, "3") == []
    assert unseen(R, "1") == R[:2]
    assert unseen(R, None) == R[:1]  # first run: only the newest release
    assert unseen(R, "unknown") == R[:1]
    assert unseen([], None) == []


def test_render() -> None:
    text = render(R[:2], "uk")
    assert "версія 3" in text and "версія 2" in text and text.index("3") < text.index("2")


async def test_announce_once_per_release(db) -> None:
    sent: list[tuple[int, str]] = []

    async def send(chat_id: int, text: str) -> int | None:
        sent.append((chat_id, text))
        return None if chat_id == -200 else 1  # -200: bot was kicked

    await announce(send, db, [-100, -200], R, "uk")
    assert [c for c, _ in sent] == [-100, -200]
    assert "версія 3" in sent[0][1] and "версія 2" not in sent[0][1]

    sent.clear()
    await announce(send, db, [-100, -200], R, "uk")  # restart: nothing new for -100
    assert [c for c, _ in sent] == [-200]  # not delivered before, so retried

    sent.clear()
    await announce(send, db, [-100], [Release("4", "d"), *R], "uk")  # an update
    assert len(sent) == 1 and "версія 4" in sent[0][1] and "версія 3" not in sent[0][1]
