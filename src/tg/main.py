from db.crud.main import get_solvable_homework_tasks
from ai.solve import solve_task
from ai.client import ModelRefusal
from file_handling.main import BOOKS_DIR, get_attachment_path, get_count_of_pages, get_textbook_pages, pdf_to_printed
from ai import promts
from db.crud.main import count_solution_revisions, finish_solution_revision, get_solution_revision, get_solution_revisions, start_solution_revision
from db.crud.main import get_class, get_class_groups, get_classes, get_effective_group_ids, get_homework, get_homework_file_for_groups, get_homework_for_lesson, get_homework_marks_for_day, get_homework_task_for_groups, get_homework_textbook_path, get_or_create_user, get_schedule_for_day, get_subject_names, get_user_group_ids, selection_ready, set_user_class, toggle_user_group
from db.session import SessionLocal
from db.models.homework_tasks import TaskStatus
from datetime import date, datetime, timedelta, timezone

import asyncio
import html
import logging
import re
import socket
import uuid
from aiohttp import ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.types import Update, ErrorEvent, Message, InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery, FSInputFile, BufferedInputFile, InputMediaPhoto, BotCommand
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.filters import Command
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods.base import TelegramMethod, TelegramType
from dotenv import load_dotenv
import os
from logging_setup import bind_user, reset_user, setup_logging
load_dotenv()
BOT_TOKEN = os.getenv("BOT_API_KEY")
# Прокси для Bot API: нужен там, где telegram недоступен напрямую — в РФ
# провайдеры режут 149.154.160.0/20 и 91.108.4.0/22. Пусто — работаем без прокси.
BOT_PROXY = os.getenv("BOT_PROXY") or None
# Адрес Bot API, если api.telegram.org недоступен вообще (не только по TCP):
# запросы идут на зеркало, а оно уже ходит в Telegram. Годится Cloudflare Worker
# и любой другой реверс-прокси. Пусто — стандартный api.telegram.org.
BOT_API_BASE = os.getenv("BOT_API_BASE") or None

# Таймауты запроса к Telegram. Общий — как DEFAULT_TIMEOUT в aiogram, а вот
# sock_connect важен отдельно: по умолчанию его нет, и неудачный коннект висит
# до системного таймаута ОС (~21 с на Windows), потому что SYN просто дропается.
# Общий таймаут короче 40 с намеренно: на душащем зеркале запрос либо успевает
# за пару секунд, либо висит до обрыва, и ждать сорок секунд дороже, чем
# повторить его заново (см. `_tg_request`).
REQUEST_TIMEOUT = 30
CONNECT_TIMEOUT = 10

# Сколько живёт простаивающее соединение в пуле и через сколько молчания его
# пингуем. aiohttp по умолчанию закрывает соединение через 15 с, а решение
# задачи идёт дольше — единственное рабочее соединение умирало, и ответ уходил
# по новому, которое провайдер режет.
KEEPALIVE_TIMEOUT = 300
KEEPALIVE_IDLE = 20

# Апдейты обрабатываются параллельно, а соединений к Telegram держим три
# (см. BotSession): long polling занимает одно, ответы идут по остальным и
# не ждут, пока опрос отпустит соединение. Меньше — отправка ждёт освобождения
# и на Windows висит до таймаута; десятками — лишние коннекты на этой сети
# дороги. Long polling короткий (2 с): каждый его цикл — запрос через зеркало
# Bot API (~43 тыс. в сутки), а длиннее он ничего не ускоряет.
POLLING_TIMEOUT = 2
# Сколько апдейтов обрабатываем одновременно: очередь из сотни задач держала бы
# память и соединение без пользы.
TASKS_CONCURRENCY_LIMIT = 20

# Правки ответа: сколько раз за сутки можно перерешать одну задачу и сколько
# символов влезает в своё замечание. Лимит считается по таблице, поэтому
# перезапуск бота его не сбрасывает.
FIX_LIMIT = 5
FIX_WINDOW = timedelta(hours=24)
FIX_COMMENT_LIMIT = 300

# История правок: сколько последних показывать в списке и как называть
# пресеты. В БД лежит текст замечания, а в списке удобнее «Короче».
FIX_HISTORY_LIMIT = 10
FIX_PRESET_NAMES = {"short": "Короче", "detail": "Подробнее",
                    "reword": "Другими словами"}

# Действия правки, которые берут очередь чата сами: перерешение ждёт ИИ,
# «Отмена» возвращает ответ через `_render_answer`. Остальные (меню, ввод
# замечания) идут под очередью middleware и замок повторно не берут:
# `asyncio.Lock` не реентрантный, второй захват в том же обработчике — вечное
# ожидание.
UNLOCKED_FIX_ACTIONS = set(promts.SOLVE_FEEDBACK_PRESETS) | {"cancel"}


class FixFlow(StatesGroup):
    """Ожидание своего замечания к ответу."""
    waiting_comment = State()


class BotSession(AiohttpSession):
    """Сессия к Telegram: IPv4, прокси из `BOT_PROXY` и быстрый обрыв коннекта.

    На Windows у api.telegram.org бывает недоступен IPv6-адрес, и соединение
    висит до таймаута: старт падает с OSError 121 «Превышен таймаут семафора».
    Явный family=AF_INET убирает гонку адресов (happy eyeballs).

    Отдельно ограничен sock_connect: там, где провайдер режет Telegram по IP,
    попытка соединения должна падать за CONNECT_TIMEOUT, а не ждать ОС.
    Иначе проверка доступности занимает полминуты вместо пяти секунд.

    Если прямой доступ к api.telegram.org закрыт, адрес подменяется через
    `BOT_API_BASE` — тогда хостом в запросах становится зеркало.
    """

    def __init__(self) -> None:
        kwargs: dict = {}
        if BOT_API_BASE:
            kwargs["api"] = TelegramAPIServer.from_base(BOT_API_BASE)
        super().__init__(proxy=BOT_PROXY, timeout=REQUEST_TIMEOUT, **kwargs)
        self._connector_init["family"] = socket.AF_INET
        self._connector_init["keepalive_timeout"] = KEEPALIVE_TIMEOUT
        # Сколько соединений держать к Telegram. Одно оставлять нельзя: пока
        # getUpdates висит на нём, отправка ответа ждёт освобождения, а коннектор
        # отдаёт соединение снова опросу — на Windows ожидание тянется до
        # таймаута (проверка на локальном макете Bot API: limit=1 — отправки по
        # 30 с, limit=2 — 0.06 с). На такой сети работает уже открытое
        # соединение, а новые почти не устанавливаются, поэтому лишние держим
        # запасными, но не десятками.
        self._connector_init["limit"] = 3
        self._connector_init["limit_per_host"] = 3
        self._in_flight = 0
        self._last_request_at = 0.0

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[TelegramType],
        timeout: int | None = None,
    ) -> TelegramType:
        """Ограничивает установку соединения, а не только запрос целиком.

        aiogram передаёт сюда число (для getUpdates — свой длинный таймаут),
        а aiohttp нужен ClientTimeout, чтобы задать sock_connect отдельно.
        """
        self._in_flight += 1
        try:
            return await super().make_request(
                bot,
                method,
                timeout=ClientTimeout(
                    total=timeout or self.timeout, sock_connect=CONNECT_TIMEOUT),
            )
        finally:
            self._in_flight -= 1
            self._last_request_at = asyncio.get_running_loop().time()

    async def keep_alive(self, bot: Bot) -> None:
        """Пингует Telegram, пока бот занят своими делами — например, решает.

        Long polling само держит одно из соединений занятым, но между его
        циклами бывают паузы (backoff после обрыва, старт), а сервер закрывает
        то соединение, которое молчит. Пинг идёт по тому же соединению из пула,
        поэтому коннекта не требует, и держит его живым.
        """
        while True:
            await asyncio.sleep(KEEPALIVE_IDLE / 2)
            idle = asyncio.get_running_loop().time() - self._last_request_at
            # Пока идёт long polling, соединение занято и так: пинг не нужен,
            # а лишний коннект только помешал бы.
            if self._in_flight or idle < KEEPALIVE_IDLE:
                continue
            try:
                await bot.get_me()
                logger.debug("keep-alive: соединение живо")
            except TelegramNetworkError as error:
                logger.debug("keep-alive не прошёл: %s", error)


bot = Bot(BOT_TOKEN, session=BotSession())

logger = logging.getLogger(__name__)

# Сколько раз повторяем запрос к Telegram, если сеть не ответила. Провайдер
# душит часть адресов Cloudflare, через которые идёт зеркало Bot API: отдельные
# запросы висят 20–40 с и обрываются. Без повтора один такой обрыв оставляет
# экран недорисованным (и «часики» на кнопке), поэтому одну попытку повторяем.
TG_ATTEMPTS = 2
TG_RETRY_PAUSE = 1.0


async def _tg_request(call, what: str):
    """Повторяет обращение к Telegram при сетевой ошибке.

    `call` — функция без аргументов, возвращающая корутину: готовую корутину
    повторно запустить нельзя, а каждый вызов создаёт новую.
    """
    for attempt in range(1, TG_ATTEMPTS + 1):
        try:
            return await call()
        except TelegramNetworkError as error:
            if attempt == TG_ATTEMPTS:
                raise
            logger.warning("%s: сеть не ответила (%s), повтор %d из %d",
                           what, error, attempt + 1, TG_ATTEMPTS)
            await asyncio.sleep(TG_RETRY_PAUSE)


def _update_kind(update: Update) -> str:
    """Что пришло: текст сообщения или данные нажатой кнопки."""
    inner = update.event
    if isinstance(inner, CallbackQuery):
        return f"кнопка {inner.data}"
    if isinstance(inner, Message):
        text = (inner.text or inner.caption or "").strip()
        return f"сообщение {text[:60]!r}" if text else "сообщение без текста"
    return type(inner).__name__


class UserLogDispatcher(Dispatcher):
    """Метка `[tg:<id>]` на всё время обработки апдейта.

    Всё, что обработчик напишет в лог — включая строки решения и пересказа
    из `ai.solve`, — получит метку `[tg:<id>]` перед именем модуля. Без этого
    по боту нельзя понять, кто именно нажал кнопку и чей запрос ушёл в ИИ.

    Обёртка именно здесь, а не в outer-middleware: `aiogram.event: Update ...
    is handled` пишется в `finally` самого `feed_update`, то есть уже после
    возврата из middleware, и метку успели бы снять.
    """

    async def feed_update(self, bot: Bot, update: Update, **kwargs):
        user = getattr(update.event, "from_user", None)
        token = bind_user(getattr(user, "id", None))
        try:
            logger.info("апдейт %s: %s", update.update_id,
                        _update_kind(update))
            return await super().feed_update(bot, update, **kwargs)
        finally:
            reset_user(token)


dp = UserLogDispatcher()

# Один чат — один обработчик за раз. Экраны ученика редактируют одно сообщение
# и помнят `_last_message_id`, поэтому «день → урок → ответ» должны идти
# в порядке нажатий, хотя апдейты разных чатов обрабатываются параллельно.
_chat_locks: dict[int, asyncio.Lock] = {}
# Версия экрана чата: растёт при каждой отрисовке. Долгий обработчик (ответ
# ИИ) по ней понимает, что ученик за это время ушёл на другой экран, и кладёт
# ответ отдельным сообщением, а не затирает то, что человек читает.
_screen_version: dict[int, int] = {}


def _event_chat_id(event) -> int | None:
    """Чат события: у сообщения он свой, у кнопки — в прикреплённом."""
    chat = getattr(event, "chat", None)
    if chat is None:
        chat = getattr(getattr(event, "message", None), "chat", None)
    return getattr(chat, "id", None)


def _chat_lock(chat_id: int) -> asyncio.Lock:
    lock = _chat_locks.get(chat_id)
    if lock is None:
        lock = _chat_locks[chat_id] = asyncio.Lock()
    return lock


def _bump_screen(chat_id: int) -> None:
    _screen_version[chat_id] = _screen_version.get(chat_id, 0) + 1


class ChatOrderMiddleware(BaseMiddleware):
    """Держит очередь нажатий внутри одного чата.

    Экраны ученика редактируют одно сообщение и помнят `_last_message_id`,
    поэтому «день → урок → ответ» должны идти в порядке нажатий, хотя разные
    чаты не ждут друг друга. Долгая работа — ответ ИИ и замечание к нему —
    очередь не занимает: пока модель думает, ученик может листать дни и
    задания. Если он ушёл, ответ придёт отдельным сообщением (см.
    `_screen_version`), если остался — ляжет в тот же экран.
    """

    async def __call__(self, handler, event, data):
        chat_id = _event_chat_id(event)
        if chat_id is None:
            return await handler(event, data)
        if await _slow_work(event, data):
            return await handler(event, data)
        async with _chat_lock(chat_id):
            return await handler(event, data)


async def _slow_work(event, data) -> bool:
    """Обработчик сам управляет очередью чата: она его не держит."""
    if isinstance(event, CallbackQuery):
        callback_data = event.data or ""
        if callback_data.startswith("ai:"):
            return True
        return (callback_data.startswith("fix:")
                and callback_data.rsplit(":", 1)[-1] in UNLOCKED_FIX_ACTIONS)
    if isinstance(event, Message):
        state = data.get("state")
        return (state is not None
                and await state.get_state() == FixFlow.waiting_comment.state)
    return False


class FixPromptMiddleware(BaseMiddleware):
    """Любая кнопка, кроме экранов правки, снимает ожидание замечания.

    Иначе нажатие «день» во время ввода оставляло бы состояние, и следующее
    сообщение ученика стало бы замечанием к давно закрытому ответу.
    """

    async def __call__(self, handler, event, data):
        state = data.get("state")
        if state is not None and not (event.data or "").startswith("fix:"):
            await state.clear()
        return await handler(event, data)


dp.message.outer_middleware(ChatOrderMiddleware())
dp.callback_query.outer_middleware(ChatOrderMiddleware())
dp.callback_query.outer_middleware(FixPromptMiddleware())

# Отказы Telegram, которые не означают поломки бота: кнопку нажали, пока бот
# перезапускался или висел на медленном зеркале, и апдейт пришёл с опозданием.
# Ответить на такой callback уже нельзя, а трейсбек на пол-экрана только мешает.
BENIGN_TG_ERRORS = ("query is too old", "query ID is invalid",
                    "message is not modified")

# Отказы удаления, из-за которых не надо ронять переход на следующий экран:
# сообщение уже удалили (двойной клик) или оно старше 48 часов.
DELETE_IGNORED_ERRORS = ("message to delete not found",
                         "message can't be deleted")


@dp.errors()
async def on_error(event: ErrorEvent) -> bool:
    """Приглушает безобидные отказы Telegram, остальное пишет с трейсбеком."""
    error = event.exception
    if (isinstance(error, TelegramBadRequest)
            and any(text in str(error) for text in BENIGN_TG_ERRORS)):
        logger.debug("апдейт %s: %s", event.update.update_id, error)
        return True
    logger.error("апдейт %s: обработчик упал: %s",
                 event.update.update_id, error, exc_info=error)
    return True


# Русские названия предметов (id -> название), загружаются из БД при старте.
subject_names: dict[int, str] = {}


def subject_name(subject_id: int) -> str:
    return subject_names.get(subject_id, f"предмет {subject_id}")


async def load_subject_names() -> None:
    async with SessionLocal() as session:
        subject_names.update(await get_subject_names(session))


int_to_month = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря"
}

int_to_weekday = {
    1: "понедельник",
    2: "вторник",
    3: "среда",
    4: "четверг",
    5: "пятница",
}

# У Telegram лимит 4096 символов на сообщение, оставляем запас.
MESSAGE_LIMIT = 4000

# Последнее сообщение бота в чате (chat_id -> message_id). Экран должен быть
# именно им: иначе ниже экрана уже висит отправленный файл, и длинный ответ
# разрывается — часть 1 в экране сверху, часть 2 под файлом.
_last_message_id: dict[int, int] = {}


def _remember(message: Message) -> None:
    """Запоминает сообщение как последнее в чате."""
    _last_message_id[message.chat.id] = message.message_id


def _is_last(message: Message) -> bool:
    """Это сообщение — последнее, что бот отправил в чат?"""
    last = _last_message_id.get(message.chat.id)
    return last is None or last == message.message_id


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Режет длинный ответ на сообщения по строкам, не разрывая слова."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            cut = line.rfind(" ", 0, limit)
            if cut <= 0:
                cut = limit
            chunks.append(line[:cut])
            line = line[cut:].lstrip()
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)


def to_html(text: str) -> str:
    """Превращает **жирный** в <b>, остальной текст экранирует.

    Сообщения уходят с parse_mode="HTML": так модель может выделить
    изменённую часть предложения, а угловые скобки из заданий не ломают разметку.
    """
    result = []
    position = 0
    for match in _BOLD_RE.finditer(text):
        result.append(html.escape(text[position:match.start()]))
        result.append(f"<b>{html.escape(match.group(1))}</b>")
        position = match.end()
    result.append(html.escape(text[position:]))
    return "".join(result)


def split_html_message(text: str, limit: int = MESSAGE_LIMIT - 200) -> list[str]:
    """Режет ответ на сообщения и разметку не рвёт.

    Режем обычный текст по строкам, а потом размечаем каждый кусок: пара
    `**...**` всегда внутри строки, поэтому границы кусков её не разрывают.
    Запас 200 символов — на HTML-теги и экранирование.
    Если модель всё же оставила непарный маркер — кусок уходит без жирного.
    """
    chunks = []
    for chunk in split_message(text, limit):
        if chunk.count("**") % 2:
            chunks.append(html.escape(chunk))
        else:
            chunks.append(to_html(chunk))
    return chunks


def shorten_button_text(text: str, limit: int = 60) -> str:
    """Короткая подпись для кнопки: длинные инструкции не влезают в клавиатуру."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


def format_pages(pages: list[int]) -> str:
    """«9, 10, 11, 13» → «9–11, 13»: у параграфа страниц много."""
    if not pages:
        return ""
    ranges = []
    start = previous = pages[0]
    for page in pages[1:]:
        if page == previous + 1:
            previous = page
            continue
        ranges.append(str(start) if start == previous
                      else f"{start}–{previous}")
        start = previous = page
    ranges.append(str(start) if start == previous
                  else f"{start}–{previous}")
    return ", ".join(ranges)


def get_first_last_weekdays(year: int, week: int) -> str:
    start = date.fromisocalendar(year, week, 1)
    end = date.fromisocalendar(year, week, 7)

    s = f"{start.day} {int_to_month[start.month]} - {end.day} {int_to_month[end.month]}"
    return s


def calculate_week(year: int, week: int, operation: int):
    current_week_day = date.fromisocalendar(year, week, 1)
    new_week_day = current_week_day + timedelta(weeks=1) * operation
    new_year, new_week, _ = new_week_day.isocalendar()
    return new_year, new_week


def calculate_day(year: int, week: int, day: int, operation: int):
    current_week_day = date.fromisocalendar(year, week, day)
    new_week_day = current_week_day + timedelta(days=1) * operation
    new_year, new_week, new_day = new_week_day.isocalendar()
    return new_year, new_week, new_day


def generate_InlineKeyboardMarkup_for_week(year: int, week: int):
    lst = [[
        InlineKeyboardButton(
            text="Понедельник",
            callback_data=f"day:{year}:{week}:1"
        )
    ],
        [
            InlineKeyboardButton(
                text="Вторник",
                callback_data=f"day:{year}:{week}:2"
            )
    ],
        [
            InlineKeyboardButton(
                text="Среда",
                callback_data=f"day:{year}:{week}:3"
            )
    ],
        [
            InlineKeyboardButton(
                text="Четверг",
                callback_data=f"day:{year}:{week}:4"
            )
    ],
        [
            InlineKeyboardButton(
                text="Пятница",
                callback_data=f"day:{year}:{week}:5"
            )
    ],]
    future_year, future_week = calculate_week(year, week, 1)
    past_year, past_week = calculate_week(year, week, -1)
    lst.append([
        InlineKeyboardButton(
            text="<-",
            callback_data=f"week:{past_year}:{past_week}"
        ),
        InlineKeyboardButton(
            text="->",
            callback_data=f"week:{future_year}:{future_week}"
        ),
    ])
    return InlineKeyboardMarkup(
        inline_keyboard=lst)


def generate_InlineKeyboardMarkup_for_day(schedule, homs_files_links, year, week, day):
    lst = []
    for n, subject_id in enumerate(schedule, 1):
        s = ''
        obj = homs_files_links.get(subject_id, None)
        if obj:
            if obj.get("text", False):
                s += '📄'
            if obj.get("files", False):
                s += '📎'
            if obj.get("links", False):
                s += '➚'
        lst.append([
            InlineKeyboardButton(
                text=(s + ' ' + subject_name(subject_id)
                      ) if s else subject_name(subject_id),
                callback_data=f"lesson:{year}:{week}:{day}:{subject_id}"
            )
        ])
    future_year, future_week, future_day = calculate_day(year, week, day, 1)
    while future_day in (6, 7):
        future_year, future_week, future_day = calculate_day(
            future_year, future_week, future_day, 1)

    past_year, past_week, past_day = calculate_day(year, week, day, -1)
    while past_day in (6, 7):
        past_year, past_week, past_day = calculate_day(
            past_year, past_week, past_day, -1)

    lst.append(
        [
            InlineKeyboardButton(
                text="<-",
                callback_data=f"day:{past_year}:{past_week}:{past_day}"
            ),
            InlineKeyboardButton(
                text="->",
                callback_data=f"day:{future_year}:{future_week}:{future_day}"
            ),
        ]
    )
    lst.append(
        [
            InlineKeyboardButton(
                text="<---",
                callback_data=f"week:{year}:{week}"
            )
        ]
    )

    return InlineKeyboardMarkup(
        inline_keyboard=lst)


def generate_InlineKeyboardMarkup_for_lesson(files, links, year, week, day, subject_id, tasks):
    lst = []
    for f in files:
        lst.append([
            InlineKeyboardButton(
                text=f.title,
                callback_data=f"file:{f.id}")
        ])
    for l in links:
        lst.append([
            InlineKeyboardButton(
                text=l.title,
                url=l.url
            )
        ])
    for task in tasks:
        icon = "📖 " if task.status == TaskStatus.RETELL else "📝 "
        lst.append([
            InlineKeyboardButton(
                text=icon + shorten_button_text(task.instruction),
                callback_data=f"task:{year}:{week}:{day}:{subject_id}:{task.id}")
        ])
    lst.append(
        [
            InlineKeyboardButton(
                text="<---",
                callback_data=f"day:{year}:{week}:{day}"
            )
        ]
    )
    return InlineKeyboardMarkup(
        inline_keyboard=lst)


def generate_InlineKeyboardMarkup_for_card(year, week, day, subject_id, task, textbook_path=None):
    lst = []
    if task.status == TaskStatus.READY:
        lst.append([
            InlineKeyboardButton(
                text="🧠 Решить с ИИ",
                callback_data=f"ai:{year}:{week}:{day}:{subject_id}:{task.homework_id}:{task.id}")
        ])
    elif task.status == TaskStatus.RETELL:
        lst.append([
            InlineKeyboardButton(
                text="🧠 Пересказ с ИИ",
                callback_data=f"ai:{year}:{week}:{day}:{subject_id}:{task.homework_id}:{task.id}")
        ])
    # Страницы показываем только при реальном учебнике: без него в задаче
    # могли остаться номера из старой переподготовки.
    if task.textbook_pages and textbook_path:
        pages = list(task.textbook_pages)
        prefix = f"pg:{year}:{week}:{day}:{subject_id}:{task.id}"
        lst.append([
            InlineKeyboardButton(
                text=f"📖 Страницы учебника ({len(pages)})",
                callback_data=f"{prefix}:{pages[0]}")
        ])
        # У пересказа страниц целый параграф (15–20 штук): отдельные кнопки
        # заняли бы пол-экрана, а листать удобнее стрелками на самой странице.
        if task.status != TaskStatus.RETELL:
            # Отдельная кнопка на каждую страницу задания: в английском задание
            # ссылается и на упражнения, и на словарь далеко в конце книги.
            row = []
            for page in pages:
                label = pdf_to_printed(
                    textbook_path, page) if textbook_path else page
                row.append(InlineKeyboardButton(
                    text=str(label), callback_data=f"{prefix}:{page}"))
                if len(row) == 4:
                    lst.append(row)
                    row = []
            if row:
                lst.append(row)
    lst.append(
        [
            InlineKeyboardButton(
                text="<---",
                callback_data=f"lesson:{year}:{week}:{day}:{subject_id}"
            )
        ]
    )
    return InlineKeyboardMarkup(
        inline_keyboard=lst)


def generate_InlineKeyboardMarkup_for_page(year, week, day, subject_id, task_id, page, total):
    lst = []
    arrows = []
    if page > 1:
        arrows.append(InlineKeyboardButton(
            text="<-",
            callback_data=f"pg:{year}:{week}:{day}:{subject_id}:{task_id}:{page - 1}"))
    if page < total:
        arrows.append(InlineKeyboardButton(
            text="->",
            callback_data=f"pg:{year}:{week}:{day}:{subject_id}:{task_id}:{page + 1}"))
    if arrows:
        lst.append(arrows)
    lst.append([
        InlineKeyboardButton(
            text="<---",
            callback_data=f"task:{year}:{week}:{day}:{subject_id}:{task_id}")
    ])
    return InlineKeyboardMarkup(
        inline_keyboard=lst)


def _fix_data(year, week, day, subject_id, task_id, revision_id, action):
    """Callback правки ответа: revision_id 0 — правим базовый ответ."""
    return (f"fix:{year}:{week}:{day}:{subject_id}:{task_id}:"
            f"{revision_id}:{action}")


def _hist_data(year, week, day, subject_id, task_id, revision_id):
    """Callback истории правок: revision_id — что сейчас на экране."""
    return f"hist:{year}:{week}:{day}:{subject_id}:{task_id}:{revision_id}"


def _fix_label(comment: str, limit: int = 40) -> str:
    """Подпись правки: пресет по имени, своё замечание — в кавычках."""
    for action, name in FIX_PRESET_NAMES.items():
        if promts.SOLVE_FEEDBACK_PRESETS.get(action) == comment:
            return name
    return f"«{shorten_button_text(comment, limit)}»"


def _short_moment(moment: datetime) -> str:
    """Время правки в поясе процесса: «13.12 14:35»."""
    local = moment.astimezone()
    return f"{local.day:02d}.{local.month:02d} {local.hour:02d}:{local.minute:02d}"


def fix_history_screen(year, week, day, subject_id, task_id, shown_id,
                       revisions, base):
    """Список правок задания: что просили, когда и чем кончилось."""
    def button(text, revision_id):
        return InlineKeyboardButton(
            text=text,
            callback_data=_fix_data(year, week, day, subject_id, task_id,
                                    revision_id, "cancel"))

    # В БД правки лежат от новых к старым, в списке — в порядке, как их делали.
    history = list(reversed(revisions))
    truncated = len(history) > FIX_HISTORY_LIMIT
    if truncated:
        history = history[-FIX_HISTORY_LIMIT:]

    lines = ["🕘 Мои правки", ""]
    if base and not shown_id:
        lines.append("Сейчас открыт исходный ответ.")
    for number, revision in enumerate(history, start=1):
        line = (f"{number}. {_short_moment(revision.created_at)} — "
                f"{_fix_label(revision.comment, 60)}")
        if revision.answer is None:
            line += " — без новой версии"
        if revision.id == shown_id:
            line += " · сейчас"
        lines.append(line)
    if not history:
        lines.append("Правок пока нет.")
    if truncated:
        lines.append(f"(показаны последние {FIX_HISTORY_LIMIT})")

    rows = []
    if base:
        rows.append([button("Исходный ответ", 0)])
    for number, revision in enumerate(history, start=1):
        if revision.answer is None:
            continue
        label = f"{number}. {_fix_label(revision.comment)}"
        rows.append([button(shorten_button_text(label, 32), revision.id)])
    rows.append([button("<---", shown_id)])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def fix_menu_screen(year, week, day, subject_id, task_id, revision_id):
    """Экран «Что поправить»: частые замечания и своё."""
    def button(text, action):
        return InlineKeyboardButton(
            text=text,
            callback_data=_fix_data(year, week, day, subject_id, task_id,
                                    revision_id, action))

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [button("Сократить", "short"), button("Подробнее", "detail")],
        [button("Объяснить другими словами", "reword")],
        [button("Написать, что изменить", "own")],
        [button("<---", "cancel")],
    ])
    return "Что изменить в ответе?", markup


def fix_limit_screen(year, week, day, subject_id, task_id, revision_id):
    """Исчерпанный лимит: меню не открываем, но к ответу вернуться можно."""
    return ("Лимит правок для этого задания исчерпан. Попробуй позже.",
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="<---",
                callback_data=_fix_data(year, week, day, subject_id, task_id,
                                        revision_id, "cancel"))]]))


def fix_failure_screen(year, week, day, subject_id, task_id, revision_id,
                       answer, previous_answer):
    """Для новой версии экран ошибки не нужен. Иначе объясняем результат."""
    if _is_feedback_rejected(answer):
        logger.info("задача %d: модель отклонила замечание", task_id)
        note = ("ИИ отказался изменить ответ по этому запросу.\n\n"
                "Попробуй указать конкретную ошибку или попроси объяснить шаг решения.")
    elif not answer.strip():
        note = "Не удалось получить ответ от ИИ. Попробуй ещё раз позже."
    elif answer.split() == previous_answer.split():
        logger.info("задача %d: модель вернула прежний ответ", task_id)
        note = "ИИ вернул тот же текст. Уточни, что именно нужно изменить."
    else:
        return None

    def button(text, action):
        return InlineKeyboardButton(
            text=text,
            callback_data=_fix_data(year, week, day, subject_id, task_id,
                                    revision_id, action))

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [button("Изменить запрос", "menu")],
        [button("<---", "cancel")],
    ])
    return note, markup


def generate_InlineKeyboardMarkup_for_answer(year, week, day, subject_id, task_id,
                                             revision_id=0):
    lst = [
        [
            InlineKeyboardButton(
                text="✏️ Изменить ответ",
                callback_data=_fix_data(year, week, day, subject_id, task_id,
                                        revision_id, "menu")
            ),
            InlineKeyboardButton(
                text="🕘 Мои правки",
                callback_data=_hist_data(year, week, day, subject_id, task_id,
                                         revision_id)
            ),
        ],
        [
            InlineKeyboardButton(
                text="<---",
                callback_data=f"task:{year}:{week}:{day}:{subject_id}:{task_id}"
            ),
        ],
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=lst)


async def _tg_delete(message: Message) -> None:
    """Удаляет прежний экран, не падая, если сообщения уже нет.

    Экран заменяется удалением и отправкой, поэтому второй клик по той же
    кнопке приходит с `callback.message`, который первый клик уже удалил, и
    Telegram отвечает «message to delete not found». Ничего страшного не
    случилось: новый экран всё равно отправится.
    """
    try:
        await _tg_request(lambda: message.delete(), "удаление экрана")
    except TelegramBadRequest as error:
        if not any(text in str(error) for text in DELETE_IGNORED_ERRORS):
            raise


async def _tg_reply(message: Message, text: str, **kwargs) -> Message:
    """Короткий ответ с повтором при обрыве сети (как у экранов)."""
    sent = await _tg_request(lambda: message.answer(text, **kwargs), "ответ")
    _remember(sent)
    return sent


async def _show_text(message: Message, text: str, markup=None,
                     rendered: bool = False) -> Message:
    """Показывает текстовый экран, возвращает сообщение с экраном.

    Telegram не умеет превращать сообщение с фото в текст, поэтому если
    текущий экран — картинка, её приходится заменить (удалить и отправить).
    `rendered=True` — текст уже размечен под parse_mode=HTML.

    Если ниже экрана бот уже что-то отправил (файл вложения), экран
    переносится вниз: иначе следующий за ним ответ окажется «выше» файла.
    """
    if not rendered:
        text = to_html(text)
    _bump_screen(message.chat.id)
    if message.from_user is not None and not message.from_user.is_bot:
        # Команда /settings приходит обычным сообщением ученика: его нельзя
        # редактировать, а после перезапуска бота _last_message_id пуст и
        # _is_last() принял бы чужое сообщение за экран. Отвечаем новым.
        sent = await _tg_request(
            lambda: message.answer(text, reply_markup=markup,
                                   parse_mode="HTML"),
            "экран")
        _remember(sent)
        return sent
    if _is_last(message) and not (message.photo or message.document or message.video):
        try:
            await _tg_request(
                lambda: message.edit_text(
                    text, reply_markup=markup, parse_mode="HTML"),
                "экран")
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error):
                raise
        _remember(message)
        return message
    await _tg_delete(message)
    sent = await _tg_request(
        lambda: message.answer(text, reply_markup=markup, parse_mode="HTML"),
        "экран")
    _remember(sent)
    return sent


async def _show_photo(message: Message, image: bytes, filename: str,
                      caption: str, markup=None) -> Message:
    """Показывает страницу учебника, возвращает сообщение с экраном.

    `edit_media` работает только если в сообщении уже фото и оно последнее.
    Из текстовой карточки страницу показать можно только заменой сообщения.
    """
    photo = BufferedInputFile(image, filename=filename)
    _bump_screen(message.chat.id)
    if message.photo and _is_last(message):
        await _tg_request(
            lambda: message.edit_media(
                media=InputMediaPhoto(media=photo, caption=caption),
                reply_markup=markup,
            ),
            "страница")
        _remember(message)
        return message
    await _tg_delete(message)
    sent = await _tg_request(
        lambda: message.answer_photo(
            photo, caption=caption, reply_markup=markup),
        "страница")
    _remember(sent)
    return sent


async def _deliver_answer(message: Message, chat_id: int, screen: int,
                          text: str, markup=None, rendered: bool = False) -> Message:
    """Отдаёт готовый текст: в экран, если он не сменился, иначе новым сообщением.

    `screen` — версия экрана сразу после «Решаю задание…». Пока шёл ИИ, ученик
    мог уйти на другой экран: тогда текст нельзя класть в сообщение, которое
    он сейчас читает. Новое сообщение внизу — и ответ останется в чате.
    """
    if _screen_version.get(chat_id, 0) == screen:
        return await _show_text(message, text, markup, rendered=rendered)
    if not rendered:
        text = to_html(text)
    sent = await _tg_request(
        lambda: message.answer(text, reply_markup=markup, parse_mode="HTML"),
        "ответ")
    _remember(sent)
    return sent


async def _render_answer(message: Message, chat_id: int, screen: int, *,
                         year: int, week: int, day: int, subject_id: int,
                         task_id: int, revision_id: int, text: str) -> None:
    """Рисует ответ с заголовком и кнопками, разбивая его на части."""
    day_date = date.fromisocalendar(year, week, day)
    header = (f"{day_date.day} {int_to_month[day_date.month]} "
              f"{int_to_weekday[day]} {subject_name(subject_id)}\n\n")
    chunks = split_html_message(header + text)
    keyboard = generate_InlineKeyboardMarkup_for_answer(
        year, week, day, subject_id, task_id, revision_id)
    # Первую часть показываем в том же сообщении, остальные — новыми:
    # длинный ответ в одно сообщение Telegram не влезает.
    async with _chat_lock(chat_id):
        sent = await _deliver_answer(
            message, chat_id, screen, chunks[0],
            keyboard if len(chunks) == 1 else None, rendered=True)
        rest = chunks[1:]
        for number, chunk in enumerate(rest):
            last = number == len(rest) - 1
            sent = await _tg_request(
                lambda chunk=chunk, last=last: sent.answer(
                    chunk, reply_markup=keyboard if last else None,
                    parse_mode="HTML"),
                "ответ")
            _remember(sent)


def _is_feedback_rejected(answer: str) -> bool:
    """Модель вернула маркер отказа вместо правки (см. SOLVE_FEEDBACK_BLOCK)."""
    first_line = answer.strip().strip("`").strip().split("\n", 1)[0]
    first_line = first_line.strip(' \t\r*_`"«».').upper()
    return first_line == promts.FEEDBACK_REJECTED


async def _run_answer(message: Message, chat_id: int, screen: int, *,
                      year: int, week: int, day: int, subject_id: int,
                      task_id: int, revision_id: int, is_retell: bool,
                      feedback: str | None = None,
                      previous_answer: str | None = None,
                      revision=None) -> None:
    """Показывает ответ или отдельное сообщение о причине неудачи.

    `revision` — строка попытки правки: её закрывает этот же вызов, поэтому
    неудачная попытка остаётся в таблице с пустым ответом (лимит её считает).
    """
    try:
        answer = await solve_task(
            task_id, feedback=feedback, previous_answer=previous_answer,
            revision_id=revision_id or None)
    except ModelRefusal:
        answer = promts.FEEDBACK_REJECTED if revision is not None else ""
    except Exception:
        # Обрыв сети, лимит токенов, кривой ответ модели: без перехвата
        # экран навсегда остаётся с «Решаю задание…».
        logger.exception("задание %d: решить не удалось", task_id)
        answer = ""

    if revision is not None:
        failure = fix_failure_screen(
            year, week, day, subject_id, task_id, revision_id,
            answer, previous_answer or "")
        if failure:
            # Попытка уже записана с answer=NULL и учитывается в лимите.
            text, markup = failure
            async with _chat_lock(chat_id):
                await _deliver_answer(message, chat_id, screen, text, markup)
            return
        async with SessionLocal() as session:
            await finish_solution_revision(session, revision.id, answer)

    if answer.strip():
        await _render_answer(
            message, chat_id, screen, year=year, week=week, day=day,
            subject_id=subject_id, task_id=task_id,
            revision_id=revision.id if revision else revision_id, text=answer)
        return

    if is_retell:
        note = "Не получилось подготовить пересказ. Попробуй ещё раз."
    else:
        note = "Не получилось решить задание. Попробуй ещё раз."
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="<---",
        callback_data=f"task:{year}:{week}:{day}:{subject_id}:{task_id}")]])
    async with _chat_lock(chat_id):
        await _deliver_answer(message, chat_id, screen, note, keyboard)


def week_screen(year: int, week: int) -> tuple[str, InlineKeyboardMarkup]:
    return (get_first_last_weekdays(year, week),
            generate_InlineKeyboardMarkup_for_week(year, week))


def day_screen(schedule, homs_files_links, year: int, week: int,
               day: int) -> tuple[str, InlineKeyboardMarkup]:
    keyboard_markup = generate_InlineKeyboardMarkup_for_day(
        schedule, homs_files_links, year, week, day)
    day_date = date.fromisocalendar(year, week, day)
    text = f"{day_date.day} {int_to_month[day_date.month]} {int_to_weekday[day]}"
    return text, keyboard_markup


def class_screen(classes_):
    if not classes_:
        return "Нет доступных классов — добавь класс в БД.", None
    rows = [[InlineKeyboardButton(text=class_.title,
                                  callback_data=f"class:{class_.id}")]
            for class_ in classes_]
    return "Выбери класс:", InlineKeyboardMarkup(inline_keyboard=rows)


def groups_screen(groups, selected_ids, common_group_id):
    selected_ids = set(selected_ids)
    rows = []
    for group in groups:
        if group.id == common_group_id:
            continue
        if not group.selectable:
            rows.append([InlineKeyboardButton(
                text="❌ " + group.title,
                callback_data=f"grp_locked:{group.id}")])
            continue
        mark = "✅ " if group.id in selected_ids else ""
        rows.append([InlineKeyboardButton(
            text=mark + group.title, callback_data=f"grp:{group.id}")])
    if selection_ready(groups, list(selected_ids)):
        rows.append([InlineKeyboardButton(
            text="Готово", callback_data="grp_done")])
    rows.append([InlineKeyboardButton(
        text="Сменить класс", callback_data="class_list")])
    return "Выбери свои группы:", InlineKeyboardMarkup(inline_keyboard=rows)


async def _groups_screen(session, tg_id: int):
    """Экран выбора групп, а если класс ещё не выбран — выбора класса."""
    user = await get_or_create_user(session, tg_id)
    if user.class_id is None:
        return class_screen(await get_classes(session))
    class_ = await get_class(session, user.class_id)
    if class_ is None:
        return class_screen(await get_classes(session))
    selected = set(await get_user_group_ids(session, user.id))
    return groups_screen(
        await get_class_groups(session, user.class_id), selected,
        class_.common_group_id)


async def _group_ids(session, tg_id: int) -> list[uuid.UUID]:
    user = await get_or_create_user(session, tg_id)
    return await get_effective_group_ids(session, user.id)


async def _selection_ready(session, user) -> bool:
    if user.class_id is None:
        return False
    groups = await get_class_groups(session, user.class_id)
    if not groups:
        return False
    selected = await get_user_group_ids(session, user.id)
    return selection_ready(groups, selected)


@dp.message(Command("start"))
async def start(message: Message, state: FSMContext):
    await state.clear()
    async with SessionLocal() as session:
        user = await get_or_create_user(session, message.from_user.id)
        if await _selection_ready(session, user):
            year, week, _ = message.date.isocalendar()
            text, markup = week_screen(year, week)
        else:
            text, markup = await _groups_screen(
                session, message.from_user.id)
    await _tg_reply(message, to_html(text), reply_markup=markup,
                    parse_mode="HTML")


@dp.message(Command("settings"))
async def settings_command(message: Message, state: FSMContext):
    await state.clear()
    async with SessionLocal() as session:
        text, markup = await _groups_screen(session, message.from_user.id)
    await _show_text(message, text, markup)


@dp.callback_query(F.data == "settings")
async def settings(callback: CallbackQuery):
    await callback.answer()
    async with SessionLocal() as session:
        text, markup = await _groups_screen(
            session, callback.from_user.id)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data == "class_list")
async def class_list(callback: CallbackQuery):
    await callback.answer()
    async with SessionLocal() as session:
        text, markup = class_screen(await get_classes(session))
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("class:"))
async def choose_class(callback: CallbackQuery):
    await callback.answer()
    class_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        user = await get_or_create_user(session, callback.from_user.id)
        await set_user_class(session, user.id, class_id)
        text, markup = await _groups_screen(session, callback.from_user.id)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("grp:"))
async def choose_group(callback: CallbackQuery):
    await callback.answer()
    group_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        user = await get_or_create_user(session, callback.from_user.id)
        # Старая кнопка группы, которую успели закрыть: выбор не меняется,
        # а экран перерисовывается — ученик увидит актуальный список.
        await toggle_user_group(session, user.id, group_id)
        text, markup = await _groups_screen(session, callback.from_user.id)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("grp_locked:"))
async def choose_locked_group(callback: CallbackQuery):
    # Группу ещё не настроили: нажатие ничего не меняет и ничего не показывает.
    # Ответить Telegram всё равно надо, иначе на кнопке останутся «часики».
    await callback.answer()


@dp.callback_query(F.data == "grp_done")
async def groups_done(callback: CallbackQuery):
    await callback.answer()
    async with SessionLocal() as session:
        user = await get_or_create_user(session, callback.from_user.id)
        if await _selection_ready(session, user):
            year, week, _ = date.today().isocalendar()
            text, markup = week_screen(year, week)
        else:
            text, markup = await _groups_screen(
                session, callback.from_user.id)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("week:"))
async def week(callback: CallbackQuery):
    # «Часики» закрываем сразу, до отрисовки: на медленной сети запрос
    # с экраном может идти десятки секунд, и тогда Telegram уже не принимает
    # ответ на нажатие — «query is too old».
    await callback.answer()
    _, year, week = callback.data.split(":")
    year = int(year)
    week = int(week)
    text, markup = week_screen(year, week)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("day:"))
async def day(callback: CallbackQuery):
    await callback.answer()
    _, year, week, day = callback.data.split(":")
    year = int(year)
    week = int(week)
    day = int(day)

    async with SessionLocal() as session:
        group_ids = await _group_ids(session, callback.from_user.id)
        if not group_ids:
            text, markup = await _groups_screen(
                session, callback.from_user.id)
            await _show_text(callback.message, text, markup)
            return
        schedule = await get_schedule_for_day(session, day, group_ids)
        homs_files_links = await get_homework_marks_for_day(
            session, date.fromisocalendar(year, week, day), group_ids)
    text, markup = day_screen(schedule, homs_files_links, year, week, day)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("file:"))
async def read_file(callback: CallbackQuery):
    await callback.answer()
    _, file_id = callback.data.split(":")
    async with SessionLocal() as session:
        group_ids = await _group_ids(session, callback.from_user.id)
        homework_file = await get_homework_file_for_groups(
            session, int(file_id), group_ids)
    file_path = (get_attachment_path(int(file_id))
                 if homework_file is not None else None)
    if file_path is None:
        await _tg_reply(callback.message, "Файл не найден.")
    else:
        sent = await _tg_request(
            lambda: callback.message.answer_document(
                FSInputFile(str(file_path))),
            "файл")
        _remember(sent)


@dp.callback_query(F.data.startswith("lesson:"))
async def lesson(callback: CallbackQuery):
    await callback.answer()
    _, year, week, day, subject_id = callback.data.split(":")
    year = int(year)
    week = int(week)
    day = int(day)
    subject_id = int(subject_id)
    async with SessionLocal() as session:
        group_ids = await _group_ids(session, callback.from_user.id)
        if not group_ids:
            text, markup = await _groups_screen(
                session, callback.from_user.id)
            await _show_text(callback.message, text, markup)
            return
        homeworks_list, files, links = await get_homework_for_lesson(
            session, date.fromisocalendar(year, week, day), subject_id,
            group_ids)
        tasks = []
        for homework in homeworks_list:
            tasks.extend(await get_solvable_homework_tasks(session, homework.id))
    answer = []
    day_date = date.fromisocalendar(year, week, day)
    for homework in homeworks_list:
        if homework.text.strip():
            answer.append(homework.text)
    if not answer:
        answer = ["Нет задания"]
    keyboard = generate_InlineKeyboardMarkup_for_lesson(
        files, links, year, week, day, subject_id, tasks)
    s = f"{day_date.day} {int_to_month[day_date.month]} {int_to_weekday[day]} {subject_name(subject_id)}\n\n"
    await _show_text(callback.message, s + '\n'.join(answer), keyboard)


@dp.callback_query(F.data.startswith("task:"))
async def show_task(callback: CallbackQuery):
    await callback.answer()
    _, year, week, day, subject_id, task_id = callback.data.split(":")
    year = int(year)
    week = int(week)
    day = int(day)
    subject_id = int(subject_id)
    task_id = int(task_id)

    async with SessionLocal() as session:
        group_ids = await _group_ids(session, callback.from_user.id)
        task = await get_homework_task_for_groups(session, task_id, group_ids)
        if task is None:
            # Раньше это было всплывающим окном, но нажатие уже подтверждено
            # на входе в обработчик — второе окно Telegram отклонит.
            await _tg_reply(callback.message, "Задание не найдено.")
            return
        homework = await get_homework(session, task.homework_id)
        textbook_path = await get_homework_textbook_path(
            session, homework.id, group_ids)

    text = task.instruction
    if task.textbook_paragraphs:
        text += f"\n\nПараграфы: {', '.join(str(p) for p in task.textbook_paragraphs)}"
    if task.targets:
        text += f"\n\nНомера: {', '.join(task.targets)}"
    if task.textbook_pages and textbook_path:
        printed = [pdf_to_printed(textbook_path, page)
                   for page in task.textbook_pages]
        text += f"\n\nСтраницы: {format_pages(printed)}"
    if not task.textbook_pages and task.status == TaskStatus.NOT_SOLVABLE:
        text += "\n\nЭто задание нельзя выполнить текстом."

    keyboard = generate_InlineKeyboardMarkup_for_card(
        year, week, day, subject_id, task, textbook_path)
    await _show_text(callback.message, text, keyboard)


@dp.callback_query(F.data.startswith("pg:"))
async def show_page(callback: CallbackQuery):
    await callback.answer()
    _, year, week, day, subject_id, task_id, page = callback.data.split(":")
    year = int(year)
    week = int(week)
    day = int(day)
    subject_id = int(subject_id)
    task_id = int(task_id)
    page = int(page)

    async with SessionLocal() as session:
        group_ids = await _group_ids(session, callback.from_user.id)
        task = await get_homework_task_for_groups(session, task_id, group_ids)
    if task is None:
        await _tg_reply(callback.message, "Задание не найдено.")
        return
    pdf_path, textbook_path, task_pages, total, task_status = await _task_book(
        task_id, group_ids)
    if not task_pages or not total:
        await _tg_reply(callback.message,
                        "У этого задания нет страниц учебника")
        return

    page = max(1, min(page, total))
    image = get_textbook_pages(pdf_path, [page], display=True).get(page)
    if image is None:
        await _tg_reply(callback.message,
                        "Не удалось отрисовать страницу")
        return

    # Нумерация в подписи — как напечатано на скане, а не PDF-страница.
    printed = pdf_to_printed(textbook_path, page)
    printed_total = pdf_to_printed(textbook_path, total)
    caption = f"Стр. {printed} из {printed_total}"
    if page in task_pages:
        caption += (" · страница параграфа" if task_status == TaskStatus.RETELL
                    else " · страница задания")
    keyboard = generate_InlineKeyboardMarkup_for_page(
        year, week, day, subject_id, task_id, page, total)
    await _show_photo(callback.message, image, f"page_{page}.jpg", caption, keyboard)


async def _task_book(task_id: int, group_ids: list[uuid.UUID]) -> tuple[str | None, str | None, list[int], int, TaskStatus | None]:
    """Путь к PDF, путь учебника (для печатных номеров), страницы задания, всего страниц, статус."""
    async with SessionLocal() as session:
        task = await get_homework_task_for_groups(session, task_id, group_ids)
        if task is None or not task.textbook_pages:
            return None, None, [], 0, None
        homework = await get_homework(session, task.homework_id)
        textbook_path = await get_homework_textbook_path(
            session, homework.id, group_ids)
        if not textbook_path:
            return None, None, [], 0, task.status
        pdf_path = str(BOOKS_DIR / f"{textbook_path.strip('/')}.pdf")
        if not os.path.exists(pdf_path):
            return None, None, [], 0, task.status
        return (pdf_path, textbook_path,
                list(task.textbook_pages), get_count_of_pages(pdf_path), task.status)


@dp.callback_query(F.data.startswith("ai:"))
async def show_answer(callback: CallbackQuery):
    _, year, week, day, subject_id, homework_id, task_id = callback.data.split(
        ":")
    year = int(year)
    week = int(week)
    day = int(day)
    subject_id = int(subject_id)
    homework_id = int(homework_id)
    task_id = int(task_id)

    await callback.answer()
    chat_id = callback.message.chat.id
    async with SessionLocal() as session:
        group_ids = await _group_ids(session, callback.from_user.id)
        task = await get_homework_task_for_groups(session, task_id, group_ids)
    if task is None:
        async with _chat_lock(chat_id):
            await callback.message.answer("Задание не найдено.")
        return
    if task.status == TaskStatus.NOT_SOLVABLE:
        # Кнопка могла остаться в старом сообщении после переподготовки.
        async with _chat_lock(chat_id):
            await _show_text(callback.message,
                             "Это задание нельзя выполнить текстом.")
        return
    is_retell = task.status == TaskStatus.RETELL
    progress = "Готовлю пересказ…" if is_retell else "Решаю задание…"

    # Если ниже экрана уже лежит файл вложения, экран переносится вниз:
    # иначе ответ разорвётся на «часть 1 → файл → часть 2».
    # Версию экрана запоминаем здесь: по ней видно, ушёл ли ученик, пока
    # считался ИИ (очередь чата этот обработчик не занимает).
    async with _chat_lock(chat_id):
        message = await _show_text(callback.message, progress)
        screen = _screen_version.get(chat_id, 0)

    await _run_answer(
        message, chat_id, screen, year=year, week=week, day=day,
        subject_id=subject_id, task_id=task_id, revision_id=0,
        is_retell=is_retell)


async def _task_for_user(session, tg_id: int, task_id: int):
    """Задача из эффективных групп ученика и в решаемом статусе."""
    user = await get_or_create_user(session, tg_id)
    group_ids = await get_effective_group_ids(session, user.id)
    task = await get_homework_task_for_groups(session, task_id, group_ids)
    if task is None or task.status not in (TaskStatus.READY, TaskStatus.RETELL):
        return None
    return task


async def _fix_context(tg_id: int, task_id: int, revision_id: int):
    """Задача и ответ, который сейчас на экране: (задача, текст) или None.

    Править можно только решаемую задачу из доступных ученику групп, а
    правку — только свою и к этой задаче.
    """
    async with SessionLocal() as session:
        task = await _task_for_user(session, tg_id, task_id)
        if task is None:
            return None
        if revision_id == 0:
            return task, task.solution or ""
        revision = await get_solution_revision(
            session, revision_id, tg_id, task_id)
        if revision is None:
            return None
        return task, revision.answer or ""


async def _revisions_left(session, tg_id: int, task_id: int) -> int:
    used = await count_solution_revisions(
        session, tg_id, task_id, datetime.now(timezone.utc) - FIX_WINDOW)
    return FIX_LIMIT - used


async def _run_revision(message: Message, chat_id: int, tg_id: int, *,
                        year: int, week: int, day: int, subject_id: int,
                        task_id: int, revision_id: int, is_retell: bool,
                        previous_answer: str, comment: str) -> None:
    """Перерешение по замечанию: попытка в таблице → прогресс → ИИ → экран."""
    async with SessionLocal() as session:
        revision = await start_solution_revision(
            session, task_id, tg_id, comment)
    async with _chat_lock(chat_id):
        progress = await _show_text(
            message, "Готовлю пересказ…" if is_retell else "Решаю задание…")
        screen = _screen_version.get(chat_id, 0)
    await _run_answer(
        progress, chat_id, screen, year=year, week=week, day=day,
        subject_id=subject_id, task_id=task_id, revision_id=revision_id,
        is_retell=is_retell, feedback=comment, previous_answer=previous_answer,
        revision=revision)


@dp.callback_query(F.data.startswith("fix:"))
async def fix_answer(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    _, year, week, day, subject_id, task_id, revision_id, action = (
        callback.data.split(":"))
    year = int(year)
    week = int(week)
    day = int(day)
    subject_id = int(subject_id)
    task_id = int(task_id)
    revision_id = int(revision_id)
    chat_id = callback.message.chat.id
    tg_id = callback.from_user.id
    # Экран правки закрывает ввод замечания: пресет и «своё» уже не ждут текст.
    await state.clear()

    context = await _fix_context(tg_id, task_id, revision_id)
    if context is None:
        await callback.message.answer("Задание не найдено.")
        return
    task, previous_answer = context
    if not previous_answer:
        await callback.message.answer("Ответа к этому заданию больше нет.")
        return

    if action == "cancel":
        # Возврат к ответу без ИИ: экран правки заменяется прежним ответом.
        await _render_answer(
            callback.message, chat_id, _screen_version.get(chat_id, 0),
            year=year, week=week, day=day, subject_id=subject_id,
            task_id=task_id, revision_id=revision_id, text=previous_answer)
        return

    async with SessionLocal() as session:
        left = await _revisions_left(session, tg_id, task_id)
    if left <= 0:
        logger.info("задача %d: правки исчерпаны за сутки", task_id)
        text, markup = fix_limit_screen(
            year, week, day, subject_id, task_id, revision_id)
        await _show_text(callback.message, text, markup)
        return

    if action == "menu":
        text, markup = fix_menu_screen(
            year, week, day, subject_id, task_id, revision_id)
        await _show_text(callback.message, text, markup)
        return

    if action == "own":
        await state.set_state(FixFlow.waiting_comment)
        await state.update_data(
            year=year, week=week, day=day, subject_id=subject_id,
            task_id=task_id, revision_id=revision_id)
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Отмена",
            callback_data=_fix_data(year, week, day, subject_id, task_id,
                                    revision_id, "cancel"))]])
        await _show_text(
            callback.message,
            "Напиши одним сообщением, что изменить в ответе "
            f"(до {FIX_COMMENT_LIMIT} символов).", markup)
        return

    comment = promts.SOLVE_FEEDBACK_PRESETS.get(action)
    if comment is None:
        return
    await _run_revision(
        callback.message, chat_id, tg_id, year=year, week=week, day=day,
        subject_id=subject_id, task_id=task_id, revision_id=revision_id,
        is_retell=task.status == TaskStatus.RETELL,
        previous_answer=previous_answer, comment=comment)


@dp.message(FixFlow.waiting_comment)
async def apply_fix_comment(message: Message, state: FSMContext):
    data = await state.get_data()
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        # Не текст (фото, стикер) или чужая команда: замечанием это не считаем.
        await message.answer("Пришли замечание текстом или нажми «Отмена».")
        return
    if len(text) > FIX_COMMENT_LIMIT:
        await message.answer(
            f"Замечание длиннее {FIX_COMMENT_LIMIT} символов — сократи.")
        return
    await state.clear()
    try:
        year, week, day, subject_id, task_id, revision_id = (
            int(data["year"]), int(data["week"]), int(data["day"]),
            int(data["subject_id"]), int(data["task_id"]),
            int(data["revision_id"]))
    except (KeyError, TypeError, ValueError):
        await message.answer(
            "Не понял, к какому ответу замечание. Открой задание заново.")
        return

    tg_id = message.from_user.id
    chat_id = message.chat.id
    context = await _fix_context(tg_id, task_id, revision_id)
    if context is None:
        await message.answer("Задание не найдено.")
        return
    task, previous_answer = context
    if not previous_answer:
        await message.answer("Ответа к этому заданию больше нет.")
        return
    async with SessionLocal() as session:
        left = await _revisions_left(session, tg_id, task_id)
    if left <= 0:
        logger.info("задача %d: правки исчерпаны за сутки", task_id)
        notice, markup = fix_limit_screen(
            year, week, day, subject_id, task_id, revision_id)
        await message.answer(notice, reply_markup=markup)
        return

    await _run_revision(
        message, chat_id, tg_id, year=year, week=week, day=day,
        subject_id=subject_id, task_id=task_id, revision_id=revision_id,
        is_retell=task.status == TaskStatus.RETELL,
        previous_answer=previous_answer, comment=text)


@dp.callback_query(F.data.startswith("hist:"))
async def fix_history(callback: CallbackQuery):
    await callback.answer()
    _, year, week, day, subject_id, task_id, revision_id = callback.data.split(
        ":")
    year = int(year)
    week = int(week)
    day = int(day)
    subject_id = int(subject_id)
    task_id = int(task_id)
    revision_id = int(revision_id)
    tg_id = callback.from_user.id

    async with SessionLocal() as session:
        task = await _task_for_user(session, tg_id, task_id)
        if task is None:
            await callback.message.answer("Задание не найдено.")
            return
        revisions = await get_solution_revisions(
            session, tg_id, task_id, FIX_HISTORY_LIMIT + 1)
        base = task.solution or ""

    text, markup = fix_history_screen(
        year, week, day, subject_id, task_id, revision_id, revisions, base)
    await _show_text(callback.message, text, markup)


START_RETRY_PAUSE = 2
START_LOG_EVERY = 10


async def main():
    setup_logging("bot")
    # Названия предметов кэшируем один раз: экраны рисуются из памяти,
    # без запроса в БД на каждое нажатие.
    await load_subject_names()
    try:
        await _tg_request(
            lambda: bot.set_my_commands([
                BotCommand(command="start", description="Открыть дневник"),
                BotCommand(command="settings", description="Изменить класс"),
            ]),
            "меню команд")
    except TelegramNetworkError as error:
        logger.warning("меню команд не обновлено: %s", error)
    logger.info("бот запущен")
    # Ссылку на задачу держим: иначе сборщик мусора может её забрать.
    keepalive = asyncio.create_task(bot.session.keep_alive(bot))
    await start_polling()
    keepalive.cancel()


async def start_polling() -> None:
    """Запускает polling, дожидаясь доступности Telegram сколько потребуется.

    Отдельная проверка доступности не нужна: первый же bot.me() и есть она.
    Неудачный коннект обрывается через CONNECT_TIMEOUT, так что попытки идут
    примерно раз в 7 секунд.

    Апдейты обрабатываются параллельно (`handle_as_tasks=True`): пока один
    ученик ждёт ИИ, остальные нажатия забираются и обрабатываются. Сеть — три
    соединения в пуле (`limit=3` в BotSession): long polling занимает одно, а
    ответы идут по остальным и не ждут, пока опрос его отпустит. Новых
    коннектов при этом почти не открывается — на этой сети они удаются редко.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            await dp.start_polling(
                bot, handle_as_tasks=True,
                polling_timeout=POLLING_TIMEOUT,
                tasks_concurrency_limit=TASKS_CONCURRENCY_LIMIT)
            return
        except TelegramNetworkError as error:
            if attempt == 1:
                logger.warning(
                    "нет связи с Telegram (%s), жду и пробую снова", error)
            elif attempt % START_LOG_EVERY == 0:
                logger.warning(
                    "связи с Telegram всё ещё нет, попытка %d", attempt)
            else:
                logger.debug(
                    "нет связи с Telegram, попытка %d: %s", attempt, error)
            await asyncio.sleep(START_RETRY_PAUSE)


if __name__ == "__main__":
    asyncio.run(main())
