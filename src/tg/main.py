from db.crud.main import get_visible_homework_tasks
from ai.solve import solve_task
from ai.client import ModelRefusal
from file_handling.main import BOOKS_DIR, get_attachment_path, pdf_to_printed
from ai import promts
from db.crud.main import count_solution_revisions, finish_solution_revision, get_solution_revision, get_solution_revisions, start_solution_revision
from db.crud.main import get_class, get_class_groups, get_classes, get_effective_group_ids, get_homework, get_homework_file_for_groups, get_homework_for_lesson, get_homework_marks_for_day, get_homework_task_for_groups, get_homework_textbook_path, get_or_create_user, get_schedule_for_day, get_subject_names, get_user_group_ids, selection_ready, set_user_class, toggle_user_group
from db.session import SessionLocal
from db.models.homework_tasks import TaskStatus
from collections import deque
from datetime import date, datetime, timedelta, timezone

import asyncio
import html
import logging
import re
import uuid
from aiogram import Bot, Dispatcher, F
from aiogram.types import BotCommandScopeChat, InputRichMessage
from aiogram.types import Update, ErrorEvent, Message, InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery, BotCommand
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.utils.backoff import BackoffConfig
from tg.admin import PERIODS, SECTIONS, admin_screen
from tg.diagnostics import ADMIN_ID, LOG_TAB, server_screen
from tg.file_cache import file_version, send_attachment
from tg.formulas import format_formulas
from tg.pages import page_count, send_page
from tg.session import BotSession
from tg.stream import stream_preview
from tg.transport import POLLING_TIMEOUT, acknowledge
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.filters import Command
from dotenv import load_dotenv
import os
from logging_setup import bind_user, reset_user, setup_logging
load_dotenv()
BOT_TOKEN = os.getenv("BOT_API_KEY")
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


bot = Bot(BOT_TOKEN, session=BotSession())
logger = logging.getLogger(__name__)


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

    def __init__(self):
        self.pending = set()

    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery):
            task = asyncio.create_task(acknowledge(event))
            self.pending.add(task)
            task.add_done_callback(self.pending.discard)
        chat_id = _event_chat_id(event)
        if chat_id is None:
            return await handler(event, data)
        if _retired(event):
            return
        if await _slow_work(event, data):
            return await handler(event, data)
        async with _chat_lock(chat_id):
            if _retired(event):
                return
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
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", limit // 2, limit + 1)
        if cut < 0:
            cut = text.rfind(" ", limit // 2, limit + 1)
        if cut < 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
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
        icon = "📝 " if task.status == TaskStatus.READY else "📖 "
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
        if task.status == TaskStatus.READY:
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
    elif format_formulas(answer).split() == format_formulas(previous_answer).split():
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


_old_screens = deque(maxlen=512)
_deletions = set()


def _retired(event):
    return (isinstance(event, CallbackQuery) and event.message is not None
            and (event.message.chat.id, event.message.message_id) in _old_screens)


def _replace_screen(previous, sent):
    _remember(sent)
    _old_screens.append((previous.chat.id, previous.message_id))
    task = asyncio.create_task(_tg_delete(previous))
    _deletions.add(task)
    task.add_done_callback(_deletions.discard)


async def _tg_delete(message: Message) -> None:
    try:
        await message.delete()
    except TelegramAPIError as error:
        key = (message.chat.id, message.message_id)
        if key in _old_screens:
            _old_screens.remove(key)
        if not any(text in str(error) for text in DELETE_IGNORED_ERRORS):
            logger.warning("Не удалось удалить старый экран: %s", type(error).__name__)


async def _tg_reply(message: Message, text: str, **kwargs) -> Message:
    sent = await message.answer(text, **kwargs)
    _remember(sent)
    return sent


async def _show_text(message: Message, text: str, markup=None,
                     rendered: bool = False) -> Message:
    """Показывает текстовый экран, возвращает сообщение с экраном.

    Telegram не умеет превращать сообщение с фото в текст, поэтому если
    текущий экран — картинка, сначала отправляем текст, затем удаляем фото.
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
        sent = await message.answer(text, reply_markup=markup, parse_mode="HTML")
        _remember(sent)
        return sent
    if _is_last(message) and not (message.photo or message.document or message.video):
        try:
            await message.edit_text(
                text, reply_markup=markup, parse_mode="HTML")
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error):
                raise
        _remember(message)
        return message
    sent = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    _replace_screen(message, sent)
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
    sent = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    _remember(sent)
    return sent


def answer_header(year, week, day, subject_id):
    day_date = date.fromisocalendar(year, week, day)
    return (f"{day_date.day} {int_to_month[day_date.month]} "
            f"{int_to_weekday[day]} {subject_name(subject_id)}")


def answer_screen(year, week, day, subject_id, task_id, revision_id, text, page=0):
    header = answer_header(year, week, day, subject_id)
    chunks = split_html_message(f"{header}\n\n{text}")
    keyboard = generate_InlineKeyboardMarkup_for_answer(
        year, week, day, subject_id, task_id, revision_id)
    if len(chunks) == 1:
        return chunks[0], keyboard

    page = max(0, min(page, len(chunks) - 1))
    prefix = f"ans:{year}:{week}:{day}:{subject_id}:{task_id}:{revision_id}"
    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(
            text="← Предыдущая часть", callback_data=f"{prefix}:{page - 1}"))
    if page + 1 < len(chunks):
        buttons.append(InlineKeyboardButton(
            text="Далее →", callback_data=f"{prefix}:{page + 1}"))
    keyboard.inline_keyboard.insert(0, buttons)
    return f"<b>Часть {page + 1} из {len(chunks)}</b>\n\n{chunks[page]}", keyboard


async def _deliver_rich(message, chat_id, screen, rich, keyboard):
    current = _screen_version.get(chat_id, 0) == screen
    own = message.from_user is None or message.from_user.is_bot
    if current and own and _is_last(message) and not (message.photo or message.document or message.video):
        try:
            await message.edit_text(rich_message=rich, reply_markup=keyboard, parse_mode=None)
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error):
                raise
        _remember(message)
        action = "редактирование"
    else:
        sent = await message.bot.send_rich_message(
            chat_id=chat_id, rich_message=rich, reply_markup=keyboard,
            message_thread_id=message.message_thread_id if message.is_topic_message else None)
        if current and own:
            _replace_screen(message, sent)
        else:
            _remember(sent)
        action = "новое сообщение"
    if current:
        _bump_screen(chat_id)
    return action


async def _render_answer(message: Message, chat_id: int, screen: int, *,
                         year: int, week: int, day: int, subject_id: int,
                         task_id: int, revision_id: int, text: str) -> None:
    args = year, week, day, subject_id, task_id, revision_id
    header = answer_header(year, week, day, subject_id)
    if text.startswith("rich-html:\n"):
        text = text.removeprefix("rich-html:\n")
        rich = InputRichMessage(html=text)
    else:
        rich = InputRichMessage(markdown=f"## {header}\n\n{format_formulas(text)}")
    started = asyncio.get_running_loop().time()
    async with _chat_lock(chat_id):
        locked = asyncio.get_running_loop().time()
        if len(rich.markdown or rich.html) <= 32768:
            keyboard = generate_InlineKeyboardMarkup_for_answer(*args)
            try:
                action = await _deliver_rich(message, chat_id, screen, rich, keyboard)
                logger.info("Ответ задачи %d: очередь %.2f с, Telegram подтвердил %s за %.2f с",
                            task_id, locked - started, action, asyncio.get_running_loop().time() - locked)
                return
            except TelegramBadRequest:
                logger.warning("Telegram отклонил Rich Message задачи %d, показываю текст", task_id)
        content, keyboard = answer_screen(*args, text)
        await _deliver_answer(message, chat_id, screen, content, keyboard, rendered=True)
        logger.info("Ответ задачи %d: Telegram подтвердил текст за %.2f с",
                    task_id, asyncio.get_running_loop().time() - locked)


@dp.callback_query(F.data.startswith("ans:"))
async def answer_page(callback: CallbackQuery):
    year, week, day, subject_id, task_id, revision_id, page = map(
        int, callback.data.split(":")[1:])
    context = await _fix_context(callback.from_user.id, task_id, revision_id)
    if not context or not context[1]:
        await _tg_reply(callback.message, "Ответ больше недоступен.")
        return
    content, keyboard = answer_screen(
        year, week, day, subject_id, task_id, revision_id, context[1], page)
    await _show_text(callback.message, content, keyboard, rendered=True)


def _is_feedback_rejected(answer: str) -> bool:
    """Модель вернула маркер отказа вместо правки (см. SOLVE_FEEDBACK_BLOCK)."""
    first_line = answer.strip().strip("`").strip().split("\n", 1)[0]
    first_line = first_line.strip(' \t\r*_`"«».').upper()
    return first_line == promts.FEEDBACK_REJECTED


def progress_keyboard(year, week, day, subject_id, task_id):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="<---", callback_data=f"task:{year}:{week}:{day}:{subject_id}:{task_id}")]])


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
    keyboard = progress_keyboard(year, week, day, subject_id, task_id)
    header = answer_header(year, week, day, subject_id)
    started = asyncio.get_running_loop().time()
    first_preview = True
    previous_text = " ".join(format_formulas(previous_answer or "").split())

    async def update(text):
        nonlocal first_preview
        content = f"## {header}\n\n{text}"
        if len(content) > 32768 or _is_feedback_rejected(text):
            return False
        if previous_text and previous_text.startswith(" ".join(text.split())):
            return True
        async with _chat_lock(chat_id):
            if _screen_version.get(chat_id, 0) != screen or not _is_last(message):
                return False
            async with asyncio.timeout(1.5):
                await message.edit_text(
                    rich_message=InputRichMessage(markdown=content),
                    reply_markup=keyboard, parse_mode=None)
            if first_preview:
                logger.info("Задача %d: Telegram подтвердил первый фрагмент через %.2f с",
                            task_id, asyncio.get_running_loop().time() - started)
                first_preview = False
        return True

    try:
        async with stream_preview(update) as on_text:
            answer = await solve_task(
                task_id, feedback=feedback, previous_answer=previous_answer,
                revision_id=revision_id or None, on_text=on_text)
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


async def show_admin(message, user_id, section, period, state):
    if (user_id != ADMIN_ID or not isinstance(message, Message)
            or message.chat.type != "private" or message.chat.id != ADMIN_ID):
        return
    if period not in PERIODS:
        return
    if section not in SECTIONS and section != "server" and not LOG_TAB.fullmatch(section):
        return
    await state.clear()
    if section == "server":
        text, markup = await server_screen(period)
    else:
        text, markup = await asyncio.to_thread(admin_screen, section, period, subject_names)
    await _show_text(message, text, markup)


@dp.message(Command("admin"))
async def admin_command(message: Message, state: FSMContext):
    if message.from_user:
        await show_admin(message, message.from_user.id, "home", "7", state)


@dp.callback_query(F.data.startswith("admin:"))
async def admin_callback(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    if len(parts) == 3:
        await show_admin(callback.message, callback.from_user.id, parts[1], parts[2], state)


@dp.message(Command("settings"))
async def settings_command(message: Message, state: FSMContext):
    await state.clear()
    async with SessionLocal() as session:
        text, markup = await _groups_screen(session, message.from_user.id)
    await _show_text(message, text, markup)


@dp.callback_query(F.data == "settings")
async def settings(callback: CallbackQuery):
    async with SessionLocal() as session:
        text, markup = await _groups_screen(
            session, callback.from_user.id)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data == "class_list")
async def class_list(callback: CallbackQuery):
    async with SessionLocal() as session:
        text, markup = class_screen(await get_classes(session))
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("class:"))
async def choose_class(callback: CallbackQuery):
    class_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        user = await get_or_create_user(session, callback.from_user.id)
        await set_user_class(session, user.id, class_id)
        text, markup = await _groups_screen(session, callback.from_user.id)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("grp:"))
async def choose_group(callback: CallbackQuery):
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
    pass


@dp.callback_query(F.data == "grp_done")
async def groups_done(callback: CallbackQuery):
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
    _, year, week = callback.data.split(":")
    year = int(year)
    week = int(week)
    text, markup = week_screen(year, week)
    await _show_text(callback.message, text, markup)


@dp.callback_query(F.data.startswith("day:"))
async def day(callback: CallbackQuery):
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
        sent = await send_attachment(callback.message, file_path)
        _remember(sent)


@dp.callback_query(F.data.startswith("lesson:"))
async def lesson(callback: CallbackQuery):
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
            tasks.extend(await get_visible_homework_tasks(session, homework.id))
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
    if not task.textbook_pages:
        await _tg_reply(callback.message, "У этого задания нет страниц учебника.")
        return

    async with SessionLocal() as session:
        textbook_path = await get_homework_textbook_path(
            session, task.homework_id, group_ids)
    if not textbook_path:
        await _tg_reply(callback.message, "Учебник для этого задания не найден.")
        return

    message = callback.message
    try:
        book = file_version(str(BOOKS_DIR / f"{textbook_path.strip('/')}.pdf"))
        total = page_count(book)
        page = max(1, min(page, total))
        printed = pdf_to_printed(textbook_path, page)
        printed_total = pdf_to_printed(textbook_path, total)
        caption = f"Стр. {printed} из {printed_total}"
        if page in task.textbook_pages:
            caption += (" · страница параграфа" if task.status == TaskStatus.RETELL
                        else " · страница задания")
        keyboard = generate_InlineKeyboardMarkup_for_page(
            year, week, day, subject_id, task_id, page, total)
        edit = _is_last(message) and bool(message.photo or message.text)
        sent = await send_page(message, book, page, caption, keyboard, edit)
    except TelegramAPIError as error:
        logger.warning("Страница %d: ошибка Telegram %s", page, type(error).__name__)
        await _tg_reply(message, "Не удалось показать страницу. Попробуй открыть её ещё раз.")
        return
    except (OSError, RuntimeError, ValueError, IndexError, KeyError):
        logger.exception("Не удалось прочитать страницу %d", page)
        await _tg_reply(message, "Не удалось открыть страницу учебника. Попробуй позже.")
        return

    _bump_screen(message.chat.id)
    if edit:
        _remember(sent)
    else:
        _replace_screen(message, sent)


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
    if task.solution:
        await _render_answer(
            callback.message, chat_id, _screen_version.get(chat_id, 0),
            year=year, week=week, day=day, subject_id=subject_id,
            task_id=task_id, revision_id=0, text=task.solution)
        return

    is_retell = task.status == TaskStatus.RETELL
    progress = "Готовлю пересказ…" if is_retell else "Решаю задание…"

    # Версию экрана запоминаем здесь: по ней видно, ушёл ли ученик, пока
    # считался ИИ (очередь чата этот обработчик не занимает).
    async with _chat_lock(chat_id):
        message = await _show_text(callback.message, progress,
                                   progress_keyboard(year, week, day, subject_id, task_id))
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
            message, "Готовлю пересказ…" if is_retell else "Решаю задание…",
            progress_keyboard(year, week, day, subject_id, task_id))
        screen = _screen_version.get(chat_id, 0)
    await _run_answer(
        progress, chat_id, screen, year=year, week=week, day=day,
        subject_id=subject_id, task_id=task_id, revision_id=revision_id,
        is_retell=is_retell, feedback=comment, previous_answer=previous_answer,
        revision=revision)


@dp.callback_query(F.data.startswith("fix:"))
async def fix_answer(callback: CallbackQuery, state: FSMContext):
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


async def main():
    setup_logging("bot")
    await load_subject_names()
    async with bot.context():
        try:
            commands = [
                BotCommand(command="start", description="Открыть дневник"),
                BotCommand(command="settings", description="Изменить класс"),
            ]
            await bot.set_my_commands(commands)
            await bot.set_my_commands(
                [*commands, BotCommand(command="admin", description="Панель администратора")],
                scope=BotCommandScopeChat(chat_id=ADMIN_ID))
        except TelegramBadRequest as error:
            logger.warning("Не удалось обновить меню команд: %s", error.message)
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter):
            logger.warning("Не удалось обновить меню команд")

        delay = 1
        while True:
            try:
                await dp.start_polling(
                    bot, handle_as_tasks=True, close_bot_session=False,
                    polling_timeout=POLLING_TIMEOUT,
                    backoff_config=BackoffConfig(min_delay=1, max_delay=30,
                                                 factor=1.7, jitter=0.1),
                    tasks_concurrency_limit=TASKS_CONCURRENCY_LIMIT)
                return
            except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as error:
                pause = getattr(error, "retry_after", delay)
                logger.warning("Запуск polling: %s, повтор через %s с",
                               type(error).__name__, pause)
                await asyncio.sleep(pause)
                delay = min(delay * 2, 30)


if __name__ == "__main__":
    asyncio.run(main())
