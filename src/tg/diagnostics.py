import asyncio
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from db.session import SessionLocal
from logging_setup import BACKUP_COUNT, LOG_DIR, PROJECT_ROOT

ADMIN_ID = 5723207419
LOG_TAB = re.compile(r"logs-(bot|worker)-(all|warn|error)-([0-9])")
_LINE = re.compile(
    r"\d{4}-(\d\d)-(\d\d) (\d\d:\d\d:\d\d) (INFO|WARNING|ERROR|CRITICAL) +"
    r"([\w.]{1,60})(?: \[tg:(\d+)\])?: (.*)")
_LEVELS = {"all": "Все", "warn": "⚠️ и ошибки", "error": "Ошибки"}
_PAGE_SIZE = 12


def _button(label, section, period):
    return InlineKeyboardButton(text=label, callback_data=f"admin:{section}:{period}")


async def _database_status():
    started = time.monotonic()
    try:
        async with asyncio.timeout(2), SessionLocal() as session:
            await session.scalar(text("SELECT 1"))
    except TimeoutError:
        return "PostgreSQL · нет ответа за 2 с"
    except (SQLAlchemyError, OSError):
        return "PostgreSQL · ошибка подключения"
    return f"PostgreSQL · отвечает за {(time.monotonic() - started) * 1000:.0f} мс"


def _service_status():
    try:
        result = subprocess.run(
            ["systemctl", "show", "dnevnik-bot", "dnevnik-worker",
             "--property=Id,ActiveState,NRestarts,MemoryCurrent,ActiveEnterTimestamp"],
            capture_output=True, text=True, timeout=2, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return ["Статусы systemd недоступны."]

    states = {"active": "работает", "inactive": "остановлен", "failed": "сбой",
              "activating": "запускается", "deactivating": "останавливается"}
    services = {}
    for block in result.stdout.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        services[fields.get("Id")] = fields

    lines = []
    for key, name in (("dnevnik-bot.service", "Бот"), ("dnevnik-worker.service", "Воркер")):
        info = services.get(key, {})
        state = info.get("ActiveState", "нет данных")
        lines.append(f"**{name}** · {states.get(state, state)}")
        memory = info.get("MemoryCurrent", "")
        if memory.isdecimal():
            lines.append(f"Память — {int(memory) / 2**20:.0f} МиБ")
        stamp = re.search(r"\d{4}-(\d\d)-(\d\d) (\d\d:\d\d:\d\d)", info.get("ActiveEnterTimestamp", ""))
        if state == "active" and stamp:
            lines.append(f"Запущен — {stamp[2]}.{stamp[1]} {stamp[3]}")
        if "NRestarts" in info:
            lines.append(f"Автоперезапусков — {info['NRestarts']}")
        lines.append("")
    return lines


def _cpu():
    with open("/proc/stat") as stream:
        values = list(map(int, stream.readline().split()[1:9]))
    return sum(values), values[3] + values[4]


def _server_status():
    lines = [f"**Сервер · {datetime.now():%d.%m %H:%M:%S}**", ""]
    try:
        minutes = int(float(Path("/proc/uptime").read_text().split()[0]) / 60)
        lines.append(f"Работает {minutes // 1440} д. {minutes // 60 % 24} ч. {minutes % 60} мин.")
        total, idle = _cpu()
        time.sleep(0.25)
        current, free = _cpu()
        if current > total:
            lines.append(f"Процессор — {1 - (free - idle) / (current - total):.1%}")
        ram = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)}
        used = ram["MemTotal"] - ram["MemAvailable"]
        lines.append(f"ОЗУ — {used / 2**20:.2f} из {ram['MemTotal'] / 2**20:.2f} ГиБ")
    except (OSError, KeyError, ValueError, IndexError):
        lines.append("Системные метрики Linux недоступны.")
    try:
        disk = shutil.disk_usage(PROJECT_ROOT)
        lines.append(f"Диск — свободно {disk.free / 2**30:.1f} из {disk.total / 2**30:.1f} ГиБ")
    except OSError:
        lines.append("Нет данных о диске.")
    return [*lines, "", *_service_status()]


async def server_screen(period):
    lines, database = await asyncio.gather(asyncio.to_thread(_server_status), _database_status())
    lines.append(database)
    rows = [[_button("Логи бота", "logs-bot-all-0", period),
             _button("Логи воркера", "logs-worker-all-0", period)],
            [_button("<---", "home", period), _button("Обновить", "server", period)]]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _event(message, actions):
    if match := re.match(r"апдейт \d+: кнопка (\w+)", message):
        return actions.get(match[1], "Кнопка")
    if re.match(r"апдейт \d+: сообщение", message):
        return "Сообщение"
    if match := re.match(r"Update id=\d+ is (not )?handled\. Duration (\d+) ms", message):
        return ("Пропущено" if match[1] else "Обработано") + f" за {match[2]} мс"
    if match := re.search(r"аккаунтов \d+ \(ошибок \d+\), новых ДЗ \d+, дублей \d+, [\d.]+ с", message):
        return "Синхронизация · " + match[0]
    if match := re.match(r"аккаунт .*: (новых ДЗ \d+|синк не удался|нет маршрутов предметов)", message):
        return match[1]
    if match := re.match(r"ДЗ (\d+) .*: подготовлено задач (\d+)", message):
        return f"ДЗ {match[1]} · подготовлено задач {match[2]}"
    for pattern in (
        r"Страница \d+: (?:JPEG|file_id), рендер [\d.]+ с, Telegram [\d.]+ с",
        r"Страница \d+: ошибка Telegram [A-Za-z]+",
        r"[a-zA-Z]+: [\d.]+ с, новых \d+, повторно \d+, подключение [\d.]+ с, [A-Za-z]+",
        r"[a-zA-Z]+: [A-Za-z]+, повтор через [\d.]+ с",
        r"ИИ: (?:решение|перерешение|пересказ) задачи \d+ готово? за [\d.]+ с, символов \d+(?:, [\d.]+ ₽)?",
        r"Задача \d+: Telegram подтвердил первый фрагмент через [\d.]+ с",
        r"Telegram: опрос восстановлен через [\d.]+ с, неудачных попыток \d+",
        r"Telegram за \d+ мин: запросов \d+, ошибок \d+",
        r"ДЗ \d+: (?:подготовка не удалась|разбор не дал задач|пустой текст)",
        r"нет связи с дневником|синк недель не удался|синк недель|воркер запущен|воркер остановлен",
        r"Ошибка обновления токена: HTTP \d+|Start polling|Polling stopped",
        r"Telegram: нет обновлений(?: из-за (?:Request timeout error|[A-Za-z]+Error), с первой ошибки \d+ с, попыток \d+)?",
    ):
        if match := re.match(pattern, message):
            return match[0]
    if match := re.search(r"\b(?:[A-Za-z]+Error|TelegramBadRequest|TelegramRetryAfter)\b", message):
        return match[0]
    return None


def _entries(source, level, actions):
    path = Path(os.getenv("LOG_FILE") or LOG_DIR / "bot.log") if source == "bot" else LOG_DIR / "worker.log"
    for index in range(BACKUP_COUNT + 1):
        file = Path(f"{path}.{index}") if index else path
        try:
            data = file.read_bytes()
        except FileNotFoundError:
            continue
        for raw in reversed(data.splitlines()):
            if level != "all" and not raw.startswith((b"WARNING", b"ERROR", b"CRITICAL"), 20):
                continue
            match = _LINE.match(raw.decode("utf-8", errors="replace"))
            if not match:
                continue
            month, day, stamp, severity, module, user, message = match.groups()
            if user == str(ADMIN_ID) and severity == "INFO" and message.startswith(("апдейт ", "Update id=")):
                continue
            if level == "error" and severity == "WARNING":
                continue
            event = _event(message, actions)
            if not event and severity == "INFO":
                continue
            icon = {"INFO": "", "WARNING": "⚠️ ", "ERROR": "🔴 ", "CRITICAL": "🔴 "}[severity]
            yield f"{icon}{day}.{month} {stamp} · {module}\n{event or 'Подробности скрыты'}"


def logs_screen(tab, period, actions):
    source, level, number = tab.groups()
    page = int(number)
    title = "Бот" if source == "bot" else "Воркер"
    lines = [f"**{title} · журнал · стр. {page + 1}**", "Сначала новые события. Личные данные скрыты."]
    more = False
    try:
        for i, entry in enumerate(_entries(source, level, actions)):
            if i < page * _PAGE_SIZE:
                continue
            if i == (page + 1) * _PAGE_SIZE:
                more = True
                break
            lines.append(entry)
        if len(lines) == 2:
            lines.append("В доступных журналах таких записей нет.")
    except OSError:
        lines.append("Не удалось прочитать журнал.")

    def button(label, log=source, mode=level, index=0):
        return _button(label, f"logs-{log}-{mode}-{index}", period)

    rows = [[button(("✓ " if source == key else "") + name, log=key)
             for key, name in (("bot", "Бот"), ("worker", "Воркер"))],
            [button(("✓ " if level == key else "") + name, mode=key) for key, name in _LEVELS.items()]]
    navigation = []
    if page:
        navigation.append(button("← Новее", index=page - 1))
    if more and page < 9:
        navigation.append(button("Старее →", index=page + 1))
    if navigation:
        rows.append(navigation)
    rows.append([_button("<---", "home", period), _button("Сервер", "server", period), button("Обновить")])
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
