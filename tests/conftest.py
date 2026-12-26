from __future__ import annotations

import io
import itertools
from pathlib import Path
from types import SimpleNamespace

import pytest

from porciya_bot import i18n
from porciya_bot.config import Settings
from porciya_bot.db.models import Base
from porciya_bot.db.repo import Database

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True, scope="session")
def _locales() -> None:
    i18n.load_locales(ROOT / "locales", "uk")


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "telegram_bot_token": "123:abc",
        "anthropic_api_key": "sk-test",
        "allowed_chat_ids": "-100,-200",
        "db_path": tmp_path / "test.db",
        "timezone": "Europe/Warsaw",
        "resources_dir": ROOT,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
async def db(settings: Settings):
    database = Database(settings.db_url)
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield database
    await database.dispose()


class FakeBot:
    """Records outgoing Telegram calls."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.deleted: list[int] = []
        self._ids = itertools.count(1000)

    async def send_message(self, chat_id, text, **kwargs):
        mid = next(self._ids)
        self.sent.append({"chat_id": chat_id, "text": text, "message_id": mid, **kwargs})
        return SimpleNamespace(message_id=mid)

    async def edit_message_text(self, text, *, chat_id, message_id, **kwargs):
        self.edited.append({"chat_id": chat_id, "text": text, "message_id": message_id})
        return True

    async def delete_message(self, chat_id, message_id, **kwargs):
        self.deleted.append(message_id)
        return True

    async def send_chat_action(self, *args, **kwargs):
        return True

    async def download(self, file_id, *args, **kwargs):
        return io.BytesIO(b"\xff\xd8fake-jpeg-" + file_id.encode())


@pytest.fixture
def fake_bot() -> FakeBot:
    return FakeBot()
