import logging
import os
from collections import OrderedDict
from time import monotonic

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile

logger = logging.getLogger(__name__)


def file_version(path):
    stat = os.stat(path)
    return path, stat.st_mtime_ns, stat.st_size


class FileCache:
    def __init__(self, limit):
        self.limit = limit
        self.ids = OrderedDict()

    async def send(self, key, send, extract_id):
        file_id = self.ids.get(key)
        try:
            sent = await send(file_id)
        except TelegramBadRequest as error:
            reason = error.message.lower()
            if not file_id or not any(s in reason for s in (
                    "file identifier", "file_id", "file reference", "file_reference")):
                raise
            self.ids.pop(key, None)
            sent = await send(None)

        if new_id := extract_id(sent):
            self.ids[key] = new_id
            self.ids.move_to_end(key)
            if len(self.ids) > self.limit:
                self.ids.popitem(last=False)
        return sent


documents = FileCache(1024)


async def send_attachment(message, path):
    key = (message.bot.id, file_version(path))

    async def send(file_id):
        started = monotonic()
        sent = await message.answer_document(file_id or FSInputFile(path))
        logger.info("Вложение: %s, Telegram %.3f с",
                    "file_id" if file_id else "загрузка", monotonic() - started)
        return sent

    return await documents.send(key, send, lambda sent: sent.document and sent.document.file_id)
