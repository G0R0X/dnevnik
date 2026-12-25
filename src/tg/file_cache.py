import logging
import os
from collections import OrderedDict
from time import monotonic

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from db.models.telegram_files import TelegramFile
from db.session import SessionLocal

logger = logging.getLogger(__name__)


def file_version(path):
    stat = os.stat(path)
    return os.path.abspath(path), stat.st_mtime_ns, stat.st_size


async def _stored_id(key, *, save=None, discard=None):
    bot_id, (path, modified_ns, size), page = key
    version = dict(bot_id=bot_id, path=path, page=page, modified_ns=modified_ns, size=size)
    try:
        async with SessionLocal.begin() as session:
            if save:
                query = insert(TelegramFile).values(**version, file_id=save)
                await session.execute(query.on_conflict_do_update(
                    index_elements=["bot_id", "path", "page"],
                    set_=dict(modified_ns=modified_ns, size=size, file_id=save)))
            elif discard:
                await session.execute(delete(TelegramFile).filter_by(**version, file_id=discard))
            else:
                return await session.scalar(select(TelegramFile.file_id).filter_by(**version))
    except (SQLAlchemyError, OSError) as error:
        logger.warning("Кэш файлов Telegram недоступен: %s", type(error).__name__)


class FileCache:
    def __init__(self, limit):
        self.limit = limit
        self.ids = OrderedDict()

    async def send(self, key, send, extract_id):
        file_id = self.ids.get(key) or await _stored_id(key)
        try:
            sent = await send(file_id)
        except TelegramBadRequest as error:
            reason = error.message.lower()
            if not file_id or not any(s in reason for s in (
                    "file identifier", "file_id", "file reference", "file_reference")):
                raise
            self.ids.pop(key, None)
            await _stored_id(key, discard=file_id)
            file_id = None
            sent = await send(None)

        if new_id := extract_id(sent):
            self.ids[key] = new_id
            self.ids.move_to_end(key)
            if len(self.ids) > self.limit:
                self.ids.popitem(last=False)
            if new_id != file_id:
                await _stored_id(key, save=new_id)
        return sent


documents = FileCache(1024)


async def send_attachment(message, path):
    key = (message.bot.id, file_version(path), 0)

    async def send(file_id):
        started = monotonic()
        sent = await message.answer_document(file_id or FSInputFile(path))
        logger.info("Вложение: %s, Telegram %.3f с",
                    "file_id" if file_id else "загрузка", monotonic() - started)
        return sent

    return await documents.send(key, send, lambda sent: sent.document and sent.document.file_id)
