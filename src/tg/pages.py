import logging
from functools import lru_cache
from time import monotonic

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputMediaPhoto

from file_handling.main import get_count_of_pages, get_textbook_pages
from tg.file_cache import FileCache

logger = logging.getLogger(__name__)
pages = FileCache(2048)


@lru_cache(maxsize=64)
def page_count(book):
    return get_count_of_pages(book[0])


async def send_page(message, book, page, caption, markup, edit):
    key = (message.bot.id, book, page)

    async def send(file_id):
        started = monotonic()
        if file_id:
            photo = file_id
        else:
            image = get_textbook_pages(book[0], [page], display=True)[page]
            photo = BufferedInputFile(image, filename=f"page_{page}.jpg")
        rendered = monotonic()
        try:
            if edit:
                return await message.edit_media(
                    media=InputMediaPhoto(media=photo, caption=caption),
                    reply_markup=markup)
            return await message.answer_photo(
                photo, caption=caption, reply_markup=markup)
        finally:
            logger.info("Страница %d: %s, рендер %.3f с, Telegram %.3f с",
                        page, "file_id" if isinstance(photo, str) else "JPEG",
                        rendered - started, monotonic() - rendered)

    try:
        return await pages.send(key, send, lambda sent: sent.photo[-1].file_id)
    except TelegramBadRequest as error:
        if edit and "message is not modified" in error.message.lower():
            return message
        raise
