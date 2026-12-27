import os
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from math import ceil
from pathlib import Path
from statistics import median

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from logging_setup import BACKUP_COUNT, LOG_DIR
from tg.diagnostics import ADMIN_ID, LOG_TAB, logs_screen

PERIODS = {"today": "Сегодня", "yesterday": "Вчера", "7": "7 дней", "30": "30 дней"}
SECTIONS = {"home": "Статистика", "days": "По дням", "actions": "Действия",
            "subjects": "Предметы", "ai": "Решения ИИ", "speed": "Скорость"}
ACTIONS = {
    "day": "Выбор дня", "week": "Выбор недели", "lesson": "Открытие урока",
    "task": "Карточка задания", "pg": "Страницы учебника", "file": "Вложения",
    "ai": "Решить с ИИ", "fix": "Меню и действия правки", "hist": "История правок",
    "ans": "Страницы ответа", "class": "Выбор класса", "class_list": "Список классов",
    "grp": "Выбор группы", "grp_done": "Подтверждение групп", "grp_locked": "Закрытая группа",
    "settings": "Настройки", "message": "Сообщения и команды",
}

_LOG = re.compile(r"(\d{4}-\d\d-\d\d) \d\d:\d\d:\d\d \w+ +[\w.]+ \[tg:(\d+)\]: (.+)")
_UPDATE = re.compile(r"апдейт (\d+): (?:кнопка (\S+)|сообщение)")
_DURATION = re.compile(r"Update id=(\d+) is (?:not )?handled\. Duration (\d+) ms")
_AI = re.compile(r"ИИ: (решение|пересказ|перерешение) задачи \d+ готово? за [\d.]+ с, символов \d+(?:, ([\d.]+) ₽)?")


def read_stats(start, end):
    path = Path(os.getenv("LOG_FILE") or LOG_DIR / "bot.log")
    files = [Path(f"{path}.{i}") for i in range(BACKUP_COUNT, 0, -1)] + [path]
    stats = Stats()
    updates = {}
    earlier = set()
    first, last = start.isoformat(), end.isoformat()
    for file in files:
        try:
            stream = file.open(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        with stream:
            for line in stream:
                day = line[:10]
                if not stats.since and re.fullmatch(r"\d{4}-\d\d-\d\d", day):
                    stats.since = day
                if day > last or "[tg:" not in line:
                    continue
                match = _LOG.match(line)
                if not match:
                    continue
                day, user, message = match.groups()
                if user == str(ADMIN_ID):
                    continue
                if day < first:
                    if _UPDATE.match(message):
                        earlier.add(user)
                    continue
                if event := _UPDATE.match(message):
                    number, data = event.groups()
                    if number in updates:
                        continue
                    parts = data.split(":") if data else ["message"]
                    action = parts[0]
                    updates[number] = action
                    stats.record(day, user, action)
                    if user not in earlier:
                        stats.new.add(user)
                    if action in ("lesson", "ai") and len(parts) >= 5 and parts[4].isdecimal():
                        subject = int(parts[4])
                        if action == "lesson":
                            stats.lessons[subject] += 1
                            stats.viewers[subject].add(user)
                        else:
                            stats.requests[subject] += 1
                elif duration := _DURATION.match(message):
                    number, ms = duration.groups()
                    if number in updates:
                        stats.times[updates[number]].append(int(ms))
                elif result := _AI.match(message):
                    kind, cost = result.groups()
                    stats.generations[kind] += 1
                    if cost:
                        stats.costs.append(float(cost))
                elif "TimeoutError" in message and "повтор через" not in message:
                    stats.timeouts += 1
    return stats


class Stats:
    def __init__(self):
        self.since = None
        self.new = set()
        self.days = Counter()
        self.users = defaultdict(set)
        self.actions = Counter()
        self.people = defaultdict(set)
        self.lessons = Counter()
        self.viewers = defaultdict(set)
        self.requests = Counter()
        self.generations = Counter()
        self.costs = []
        self.times = defaultdict(list)
        self.timeouts = 0

    def record(self, day, user, action):
        self.days[day] += 1
        self.users[day].add(user)
        self.actions[action] += 1
        self.people[action].add(user)

    def summary(self):
        visits = Counter(user for users in self.users.values() for user in users)
        lines = [f"Пользователей — **{len(visits)}**", f"Впервые в журнале — {len(self.new)}",
                 f"Действий — **{self.actions.total()}**"]
        if len(self.days) > 1:
            returning = {user for user, days in visits.items() if days > 1}
            lines.append(f"Заходили в разные дни — {len(returning)}")
            if self.new:
                lines.append(f"Из новых вернулись — {len(returning & self.new)} из {len(self.new)}")
        lines.extend(["", f"Открыли урок — {len(self.people['lesson'])} чел.",
                      f"Смотрели учебник — {len(self.people['pg'])} чел.",
                      f"Нажали «Решить с ИИ» — {len(self.people['ai'])} чел."])
        return lines

    def details(self, section, names):
        if section == "days":
            return ["Дата · человек · действий", *[
                f"{day[8:]}.{day[5:7]} · {len(self.users[day])} · {self.days[day]}"
                for day in sorted(self.days, reverse=True)]]
        if section == "actions":
            return ["Действие · раз · человек", *[
                f"{ACTIONS.get(key, 'Другое')} · {count} · {len(self.people[key])}"
                for key, count in self.actions.most_common()]]
        if section == "subjects":
            subjects = self.lessons | self.requests
            lines = ["Предмет · открытий урока · человек · нажатий ИИ"]
            for key in sorted(subjects, key=lambda k: self.lessons[k], reverse=True):
                name = names.get(key, f"Предмет {key}")
                lines.append(f"{name} · {self.lessons[key]} · {len(self.viewers[key])} · {self.requests[key]}")
            return lines if subjects else ["Уроки и решения пока не открывали."]
        if section == "ai":
            lines = [f"Нажатий «Решить с ИИ» — {self.actions['ai']}",
                     f"Пользователей — {len(self.people['ai'])}", "", "**Завершённые генерации**",
                     f"Решения — {self.generations['решение']}",
                     f"Пересказы — {self.generations['пересказ']}",
                     f"Правки — {self.generations['перерешение']}"]
            if self.costs:
                lines.extend(["", f"Стоимость по журналу — **{sum(self.costs):.3f} ₽**",
                              f"Цена известна для {len(self.costs)} из {self.generations.total()} генераций."])
            return lines
        if section == "speed":
            times = sorted(ms for group in self.times.values() for ms in group)
            if not times:
                return ["Нет замеров времени обработки."]
            lines = [f"Замеров — {len(times)}", f"Медиана — **{median(times):.0f} мс**",
                     f"95% за {times[ceil(len(times) * .95) - 1]} мс или быстрее",
                     f"Дольше всего — {times[-1] / 1000:.2f} с", f"Таймаутов — {self.timeouts}",
                     "", "**Медиана по действиям**"]
            for key in ("week", "day", "lesson", "task", "pg", "ai"):
                if self.times[key]:
                    lines.append(f"{ACTIONS[key]} — {median(self.times[key]):.0f} мс")
            return lines + ["", "Время от получения события до завершения обработки, включая ожидание ИИ."]
        return self.summary()


def admin_screen(section, period, names):
    if tab := LOG_TAB.fullmatch(section):
        return logs_screen(tab, period, ACTIONS)
    today = date.today()
    end = today - timedelta(days=1) if period == "yesterday" else today
    start = end - timedelta(days=int(period) - 1) if period.isdigit() else end
    dates = f"{start:%d.%m} — {end:%d.%m}" if start != end else f"{end:%d.%m}"
    lines = [f"**{SECTIONS[section]} · {dates}**", ""]
    try:
        stats = read_stats(start, end)
    except OSError:
        stats = None
    if not stats or not stats.since:
        lines.append("Журнал бота недоступен или пуст.")
    else:
        if stats.since > start.isoformat():
            lines.extend([f"Журнал доступен с {date.fromisoformat(stats.since):%d.%m.%Y}.", ""])
        lines.extend(stats.details(section, names) if stats.days else ["За этот период действий нет."])
    lines.extend(["", "Без твоего аккаунта."])

    def button(label, tab, span):
        return InlineKeyboardButton(text=label, callback_data=f"admin:{tab}:{span}")

    periods = [button(("✓ " if key == period else "") + label, section, key)
               for key, label in PERIODS.items()]
    rows = [periods[:2], periods[2:]]
    if section == "home":
        tabs = [button(label, key, period) for key, label in SECTIONS.items() if key != "home"]
        rows.extend([tabs[:2], tabs[2:4], [tabs[4]],
                     [button("Логи", "logs-bot-all-0", period), button("Сервер", "server", period)]])
        year, week, _ = today.isocalendar()
        back = InlineKeyboardButton(text="<--- Дневник", callback_data=f"week:{year}:{week}")
    else:
        back = button("<---", "home", period)
    rows.append([back, button("Обновить", section, period)])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
