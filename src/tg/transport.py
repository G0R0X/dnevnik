import asyncio
import logging

from aiogram.exceptions import (TelegramAPIError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiohttp import ClientConnectorError, ConnectionTimeoutError
from aiohttp_socks import ProxyConnectionError, ProxyTimeoutError

logger = logging.getLogger(__name__)

POLLING_TIMEOUT = 20
TIMEOUTS = {
    "answerCallbackQuery": 3,
    "editMessageText": 3,
    "editMessageReplyMarkup": 3,
    "deleteMessage": 3,
    "sendMessage": 6,
    "sendRichMessage": 6,
    "sendDocument": 90,
}
REPEATABLE = {"editMessageText", "editMessageReplyMarkup", "editMessageMedia",
              "deleteMessage", "setMyCommands", "getMe"}


def request_timeout(method, retry=False):
    if method.__api_method__ == "sendPhoto":
        return 3 if isinstance(method.photo, str) else 4
    if method.__api_method__ == "editMessageMedia" and method.media.type == "photo":
        if isinstance(method.media.media, str):
            return 5 if retry else 3
        return 6 if retry else 4
    if method.__api_method__ == "editMessageMedia":
        return 15
    if retry and method.__api_method__ in {"editMessageText", "editMessageReplyMarkup", "deleteMessage"}:
        return 6
    if method.__api_method__ == "getUpdates":
        return (method.timeout or 0) + 10
    return TIMEOUTS.get(method.__api_method__, 10)


def retry_delay(name, error):
    if name in {"getUpdates", "answerCallbackQuery"}:
        return None
    if isinstance(error, TelegramRetryAfter):
        return error.retry_after if error.retry_after <= 5 else None
    if name in REPEATABLE:
        return 0.2
    # После отправки данных Telegram мог принять сообщение до обрыва связи.
    if isinstance(error.__cause__, (ClientConnectorError, ConnectionTimeoutError,
                                    ProxyConnectionError, ProxyTimeoutError)):
        return 0.2
    return None


async def request(method, send):
    name = method.__api_method__
    try:
        return await send()
    except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as error:
        if name == "getUpdates" and isinstance(error, TelegramRetryAfter):
            logger.warning("Telegram приостановил опрос на %d с",
                           error.retry_after)
            await asyncio.sleep(error.retry_after)
            raise
        delay = retry_delay(name, error)
        if delay is None:
            raise
        logger.warning("%s: %s, повтор через %s с", name,
                       type(error.__cause__ or error).__name__, delay)
    await asyncio.sleep(delay)
    return await send(retry=True)


async def acknowledge(callback):
    try:
        await callback.answer()
    except TelegramAPIError as error:
        logger.debug("Подтверждение кнопки: %s", type(error).__name__)
