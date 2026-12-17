"""Единая настройка логирования для всех процессов проекта.

Вызывается один раз на старте процесса: `setup_logging("bot")`,
`setup_logging("worker")` или `setup_logging()` для CLI-утилит. В модулях
дальше только `logger = logging.getLogger(__name__)` и `logger.info(...)`.

Уровень задаётся переменной окружения `LOG_LEVEL` (по умолчанию `INFO`),
путь к файлу — `LOG_FILE` (по умолчанию `logs/<имя процесса>.log`).

Время в строках — местное для процесса (`TZ` из systemd-юнита). Кто именно
дёрнул обработчик, видно по `[tg:<id>]` перед именем модуля: бот привязывает
telegram id к корутине через `bind_user` на входе в middleware, поэтому метка
сама появляется во всех строках, написанных во время обработки нажатия.
"""

import logging
import os
import sys
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "logs"

# Telegram id того, кто сейчас обрабатывается. ContextVar, а не глобальная
# переменная: бот обрабатывает апдейты разных чатов параллельно, у воркера
# и CLI свои процессы — привязка должна быть у корутины, а не у процесса.
_current_user: ContextVar[int | None] = ContextVar("log_user", default=None)

# Время, уровень, [tg:<id>], имя модуля — по нему видно, откуда строка.
# Метку пользователя подставляет UserFormatter: `%(user)s` — либо « [tg:123]»,
# либо пустая строка, чтобы в воркере и CLI не было мусорных скобок.
LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s%(user)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Файл растёт на 20–30 МБ в неделю при INFO, поэтому ротация по 5 МБ:
# пять архивов, старое вытесняется само.
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 5


def bind_user(user_id: int | None):
    """Привязывает telegram id к текущей корутине. Возвращает токен для reset."""
    return _current_user.set(user_id)


def reset_user(token) -> None:
    """Снимает привязку: следующие строки снова идут без пользователя."""
    _current_user.reset(token)


class UserFormatter(logging.Formatter):
    """Добавляет к строке telegram id того, кто её вызвал (если он известен)."""

    def format(self, record: logging.LogRecord) -> str:
        user = _current_user.get()
        record.user = f" [tg:{user}]" if user else ""
        return super().format(record)


class DispatcherNoiseFilter(logging.Filter):
    def __init__(self):
        super().__init__()
        self.started = None
        self.failures = 0
        self.next_report = 0

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if message.startswith("Sleep for"):
            return False
        if message.startswith("Failed to fetch updates"):
            self.failures += 1
            if self.started is None:
                self.started = record.created
            elapsed = record.created - self.started
            if elapsed < self.next_report:
                return False
            self.next_report = next((t for t in (60, 300, 1800) if elapsed < t),
                                    elapsed + 3600)
            reason = message.partition(" - ")[2].split(":", 1)[0]
            if reason == "TelegramNetworkError":
                reason = message.partition("TelegramNetworkError: ")[2]
                reason = reason.removeprefix("HTTP Client says - ").split(":")[0]
            record.msg = "Telegram: нет обновлений из-за %s, с первой ошибки %.0f с, попыток %d"
            record.args = (reason, elapsed, self.failures)
        elif message.startswith("Connection established") and self.started is not None:
            record.msg = "Telegram: опрос восстановлен через %.1f с, неудачных попыток %d"
            record.args = (record.created - self.started, self.failures)
            self.started = None
            self.failures = self.next_report = 0
        return True


def setup_logging(name: str = "dnevnik", level: str | None = None) -> None:
    """Включает логи в консоль и в файл с ротацией.

    `name` — имя процесса, по нему называется файл: у бота и воркера они
    разные (`logs/bot.log`, `logs/worker.log`). Общий файл на два процесса
    не годится: при ротации один переименовывает файл, второй продолжает
    в него писать — на Windows это ошибка доступа, и часть логов теряется.

    `level` — уровень для консоли и файла, по умолчанию `LOG_LEVEL` или INFO.
    """
    root = logging.getLogger()
    if root.handlers:
        # Функцию зовут на старте каждого процесса, а в тестах и повторно:
        # без этой проверки каждая строка дублировалась бы.
        return

    log_level = _parse_level(level or os.getenv("LOG_LEVEL"), logging.INFO)
    root.setLevel(log_level)

    formatter = UserFormatter(LOG_FORMAT, DATE_FORMAT)

    console = logging.StreamHandler(_utf8_stream(sys.stderr))
    console.setLevel(log_level)
    console.setFormatter(formatter)
    root.addHandler(console)

    log_path = Path(os.getenv("LOG_FILE") or LOG_DIR / f"{name}.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)

    file_handler = RotatingFileHandler(
        log_path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT,
        encoding="utf-8")
    file_handler.setLevel(log_level)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    logging.getLogger("aiogram.dispatcher").addFilter(DispatcherNoiseFilter())
    # «Running job / executed successfully» раз в 20 минут полезной
    # информации не несёт; предупреждения о пропусках и падениях остаются.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def _parse_level(value: str | None, default: int) -> int:
    """Имя уровня из .env («info», «DEBUG») в число; мусор — default."""
    if not value:
        return default
    return logging.getLevelNamesMapping().get(value.strip().upper(), default)


def _utf8_stream(stream):
    """UTF-8 для консоли: на Windows по умолчанию cp1251/cp866.

    Без этого кириллица в консоли падает с UnicodeEncodeError, а сообщения
    с символами вне кодировки (стрелки, длинные тире) — вылетают целиком.
    """
    if stream is None or not hasattr(stream, "reconfigure"):
        return stream
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
    return stream
