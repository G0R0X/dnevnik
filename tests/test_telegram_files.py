from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageMedia, SendPhoto
from aiogram.types import BufferedInputFile, InputMediaPhoto
from sqlalchemy import delete

from db.models.telegram_files import TelegramFile
from db.session import SessionLocal, engine
from tg.file_cache import FileCache, file_version
from tg.transport import request_timeout


def test_photo_timeout_depends_on_upload():
    for photo, first, retry in [(BufferedInputFile(b"x", "test.jpg"), 4, 6), ("id", 3, 5)]:
        edit = EditMessageMedia(media=InputMediaPhoto(media=photo))
        assert request_timeout(SendPhoto(chat_id=1, photo=photo)) == first
        assert request_timeout(edit) == first
        assert request_timeout(edit, retry=True) == retry


@pytest.mark.integration
async def test_file_id_survives_restart_and_is_replaced_when_invalid(tmp_path):
    path = tmp_path / "test.pdf"
    path.write_bytes(b"book")
    calls = []

    async def send(file_id):
        calls.append(file_id)
        if file_id == "old":
            raise TelegramBadRequest(method=SimpleNamespace(), message="wrong file identifier")
        return "old" if len(calls) == 1 else "new"

    async def open_page(bot=1, page=1):
        return await FileCache(1).send((bot, file_version(path), page), send, str)

    try:
        await open_page()
        await open_page()
        await open_page()
        await open_page(bot=2)
        await open_page(page=2)
        path.write_bytes(b"another book")
        await open_page()
        assert calls == [None, "old", None, "new", None, None, None]
    finally:
        async with SessionLocal.begin() as session:
            await session.execute(delete(TelegramFile).filter_by(path=str(path)))
        await engine.dispose()
