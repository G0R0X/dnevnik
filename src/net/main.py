from collections import defaultdict
from pathlib import Path
from db.crud.main import get_account_routes, get_accounts, get_classes_with_groups, get_group, get_group_all_subject_ids, get_group_schedule_slots, get_group_subject_ids, get_homeworks_by_kiasuo_ids, get_subject_ids_by_name, get_subject_names, save_account_tokens, write_homeworks
from net.schemas import ScheduleResponse, Lesson
from dotenv import load_dotenv
import asyncio
from aiohttp import ClientError, ClientSession
from db.session import SessionLocal
from db.models import homeworks, homework_files, homework_links, schedule, subjects, homework_tasks
import logging
import os
import shutil
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import date, timedelta
from ai.prepare import prepare_homework
from file_handling.main import HOMEWORK_DIR
import re
import time
load_dotenv()

logger = logging.getLogger(__name__)


url_refresh = "https://diaryapi.kiasuo.ru/diary/refresh"

NETWORK_ERRORS = (ClientError, asyncio.TimeoutError, OSError)


def _is_network_error(error: BaseException) -> bool:
    """Сетевая ошибка (своя или в цепочке cause/context), а не баг в коде."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, NETWORK_ERRORS):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


class Token():
    """Токены одного аккаунта.

    `on_update` сохраняет новую пару в БД: без этого следующий синк через
    20 минут прочитал бы старые токены из таблицы accounts.
    """

    def __init__(self, access_token: str, refresh_token: str, on_update=None):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.on_update = on_update

    async def refresh(self, session: ClientSession):
        async with session.post(url_refresh, data={"refresh-token": f"{self.refresh_token}"}, headers={"Authorization": f"Bearer {self.access_token}"}) as resp:
            if resp.status != 200:
                body = await resp.text()
                logger.error("Ошибка обновления токена: HTTP %s, ответ: %s",
                             resp.status, body[:500])
                raise RuntimeError("Не удалось обновить токен")

            d = await resp.json()
            acc = d.get("accessToken")
            ref = d.get("refreshToken")
            if not acc or not ref:
                raise RuntimeError(
                    f"в ответе на refresh нет токенов, поля: {sorted(d)}")

            self.access_token = acc
            self.refresh_token = ref
            if self.on_update is not None:
                await self.on_update(acc, ref)


def year_and_week(day: date) -> tuple[int, int]:
    iso = day.isocalendar()
    return iso[0], iso[1]


def get_url_for_week(year: int, week: int, diary_id: int | None = None) -> str:
    diary_id = diary_id or os.getenv("DIARY_ID")
    if not diary_id:
        raise RuntimeError("DIARY_ID не задан — добавь id дневника в .env")
    return (f"https://diaryapi.kiasuo.ru/diary/api/schedule"
            f"?id={diary_id}&week={week}&year={year}")


async def get_data_for_week(year: int, week: int, token: Token, session: ClientSession, diary_id: int | None = None) -> ScheduleResponse:
    url = get_url_for_week(year, week, diary_id)
    for _ in range(2):
        async with session.get(url, headers={"Authorization": f"Bearer {token.access_token}"}) as response:
            if response.status == 401:
                await token.refresh(session)
                continue
            response.raise_for_status()
            data = await response.json()
            result = ScheduleResponse.model_validate(data)
            return result
    raise RuntimeError("не удалось получить расписание: токен не обновился")


async def get_data_for_day(day: date, token: Token, session, data: ScheduleResponse | None = None, diary_id: int | None = None) -> list[Lesson]:
    if data is None:
        data = await get_data_for_week(*year_and_week(day), token, session, diary_id)
    lessons = []
    for lesson in data.schedule:
        if lesson.lesson_date == day:
            lessons.append(lesson)
    return lessons


async def get_homework_for_week(year, week, token, http_session, subject_ids: dict[str, int], diary_id: int | None = None):
    homs = []

    downloaded_weeks = {}
    downloaded_days = {}
    unique_homeworks = set()
    unknown_subjects = set()
    without_lesson = 0
    duplicates = 0

    data = await get_data_for_week(year, week, token, http_session, diary_id)
    downloaded_weeks[(year, week)] = data
    for h in data.homeworks:
        homework_year, homework_week = year_and_week(h.lesson_date)

        if h.lesson_date in downloaded_days:
            data_for_day = downloaded_days[h.lesson_date]
        elif (homework_year, homework_week) in downloaded_weeks:
            data_for_day = await get_data_for_day(h.lesson_date, token, http_session, downloaded_weeks[(homework_year, homework_week)], diary_id)
            downloaded_days[h.lesson_date] = data_for_day
        else:
            data_for_week = await get_data_for_week(homework_year, homework_week, token, http_session, diary_id)
            downloaded_weeks[(homework_year, homework_week)] = data_for_week
            data_for_day = await get_data_for_day(h.lesson_date, token, http_session, data_for_week, diary_id)
            downloaded_days[h.lesson_date] = data_for_day

        sub = None
        for lesson in data_for_day:
            if h.id == lesson.created_homework_id:
                sub = lesson
                break
        if sub is None:
            without_lesson += 1
            continue
        subject_id = subject_ids.get(sub.subject)
        if subject_id is None:
            unknown_subjects.add(sub.subject)
            continue
        hom = homeworks.Homework(
            kiasuo_id=h.id, subject_id=subject_id, text=h.text,
            lesson_date=sub.lesson_date, check_at=h.check_at)
        uniq = (hom.subject_id, hom.lesson_date, hom.check_at, hom.text.lower(), tuple(
            sorted(f.title for f in h.files)), tuple(sorted(l.url for l in h.links)))
        if uniq in unique_homeworks:
            duplicates += 1
            continue
        unique_homeworks.add(uniq)
        homs.append(hom)
        for file in h.files:
            fl = homework_files.HomeworkFile(url=file.url, title=file.title)
            hom.homework_files.append(fl)
        for link in h.links:
            lk = homework_links.HomeworkLink(url=link.url, title=link.title)
            hom.homework_links.append(lk)
    if unknown_subjects:
        # Предмета нет в subjects.name_ru: синк не знает, в какую группу его класть.
        for subject in sorted(unknown_subjects):
            _warn_config_once(
                ("unknown-subject", subject),
                "неделя %d-W%02d: неизвестный предмет: %s",
                year, week, subject)
    if without_lesson:
        # В ответе API есть ДЗ, но в расписании дня нет урока с его id.
        logger.warning("неделя %d-W%02d: ДЗ без урока пропущено: %d",
                       year, week, without_lesson)
    return homs, duplicates


def _sync_links(homework: homeworks.Homework,
                parsed: homeworks.Homework) -> None:
    """Приводит ссылки ДЗ к ответу API, не трогая совпавшие строки без нужды."""
    api_by_url = {link.url: link for link in parsed.homework_links}
    for link in list(homework.homework_links):
        api_link = api_by_url.pop(link.url, None)
        if api_link is None:
            homework.homework_links.remove(link)
        else:
            link.title = api_link.title
    for api_link in api_by_url.values():
        homework.homework_links.append(
            homework_links.HomeworkLink(
                url=api_link.url, title=api_link.title))


def _remove_file_folder(file: homework_files.HomeworkFile) -> None:
    shutil.rmtree(HOMEWORK_DIR / str(file.id), ignore_errors=True)


def _rename_saved_file(file: homework_files.HomeworkFile,
                       new_title: str) -> None:
    """Переименовывает уже скачанный файл, если в дневнике сменили название."""
    folder = HOMEWORK_DIR / str(file.id)
    old_path = folder / sanitize_filename(file.title)
    new_path = folder / sanitize_filename(new_title)
    if old_path == new_path or not old_path.exists():
        return
    if new_path.exists():
        new_path.unlink()
    old_path.rename(new_path)


def _sync_files(homework: homeworks.Homework,
                parsed: homeworks.Homework) -> list[homework_files.HomeworkFile]:
    """Обновляет вложения ДЗ и возвращает новые: их надо скачать после flush."""
    api_by_url = {file.url: file for file in parsed.homework_files}
    added: list[homework_files.HomeworkFile] = []
    for file in list(homework.homework_files):
        api_file = api_by_url.pop(file.url, None)
        if api_file is None:
            homework.homework_files.remove(file)
            _remove_file_folder(file)
            continue
        if api_file.title != file.title:
            _rename_saved_file(file, api_file.title)
            file.title = api_file.title
    for api_file in api_by_url.values():
        file = homework_files.HomeworkFile(
            url=api_file.url, title=api_file.title)
        homework.homework_files.append(file)
        added.append(file)
    return added


async def sync_homework_materials(homework: homeworks.Homework,
                                  parsed: homeworks.Homework,
                                  session: AsyncSession,
                                  http_session: ClientSession) -> None:
    """Приводит вложения и ссылки ДЗ к ответу API.
    """
    _sync_links(homework, parsed)
    added = _sync_files(homework, parsed)
    if not added:
        return
    # save_file ждёт id: он задаёт папку файла на диске.
    await session.flush()
    for file in added:
        await save_file(file, http_session)


async def write_new_data(year: int, week: int, token: Token, http_session: ClientSession, db_session: AsyncSession, account_title: str, diary_id: int, routes, subject_ids: dict[str, int]):
    """Догружает неделю аккаунта: новые ДЗ добавляет, у старых обновляет даты, текст и материалы.

    `routes` — маршруты аккаунта (предмет -> группа): ДЗ получает ту группу,
    в которую попал его предмет. Предмет без маршрута пропускается: иначе
    урок исчез бы из бота молча или попал не туда.
    """
    data_from_api, duplicates = await get_homework_for_week(
        year, week, token, http_session, subject_ids, diary_id)
    data_from_api_dict = {d.kiasuo_id: d for d in data_from_api}
    existing = await get_homeworks_by_kiasuo_ids(
        db_session, data_from_api_dict)
    unrouted: set[int] = set()
    group_titles = {group.id: group.title for group in routes.values()}
    for kiasuo_id, homework in existing.items():
        parsed = data_from_api_dict[kiasuo_id]
        # Даты в дневнике правят задним числом, поэтому перезаписываем
        # их при каждой синхронизации недели.
        homework.lesson_date = parsed.lesson_date
        homework.check_at = parsed.check_at
        homework.text = parsed.text
        await sync_homework_materials(
            homework, parsed, db_session, http_session)
        group = routes.get(homework.subject_id)
        if group is None:
            unrouted.add(homework.subject_id)
            continue
        if homework.group_id != group.id:
            # Одно kiasuo_id пришло из двух аккаунтов, а маршруты разошлись.
            # Молча переносить нельзя: тогда ДЗ пропадёт у прежней группы.
            _warn_config_once(
                ("hw-group", homework.id),
                "ДЗ %d: привязано к группе «%s», маршрут ведёт в «%s» — "
                "группу не меняю", homework.id,
                group_titles.get(homework.group_id, homework.group_id),
                group.title)
    homs = []
    for kiasuo_id, homework in data_from_api_dict.items():
        if kiasuo_id in existing:
            continue
        group = routes.get(homework.subject_id)
        if group is None:
            unrouted.add(homework.subject_id)
            continue
        homework.group_id = group.id
        homs.append(homework)
    for subject_id in unrouted:
        _warn_config_once(
            ("unrouted", account_title, subject_id),
            "аккаунт %s: для предмета %d нет маршрута, ДЗ пропущены",
            account_title, subject_id)
    await write_homeworks(homs, db_session, http_session)
    return homs, duplicates


def sanitize_filename(filename: str) -> str:
    filename = Path(filename).name

    filename = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ._-]", "_", filename)

    if filename in {"", ".", ".."}:
        raise ValueError("Invalid filename")

    return filename


async def save_file(file: homework_files.HomeworkFile, session: ClientSession):

    folder_path = HOMEWORK_DIR / str(file.id)
    folder_path.mkdir(parents=True, exist_ok=True)

    safe_name = sanitize_filename(file.title)

    file_path = (folder_path / safe_name).resolve()
    base_path = folder_path.resolve()

    if not file_path.is_relative_to(base_path):
        raise ValueError("Invalid file path")

    max_size = 20 * 1024 * 1024
    total_size = 0
    file_url = "https://diaryapi.kiasuo.ru" + file.url
    logger.debug("скачиваю вложение %s -> %s", file.title, file_path)

    try:
        async with session.get(file_url) as response:
            response.raise_for_status()

            with open(file_path, "wb") as f:
                async for chunk in response.content.iter_chunked(64*1024):
                    total_size += len(chunk)

                    if total_size > max_size:
                        raise ValueError("File is too large")

                    f.write(chunk)
    except Exception:
        file_path.unlink(missing_ok=True)
        raise

    logger.info("вложение %s сохранено: %d КБ", file.title, total_size // 1024)


def _sync_weeks_back() -> int:
    """Сколько прошлых недель синкать: дневник выставляет ДЗ задним числом."""
    raw = os.getenv("SYNC_WEEKS_BACK", "4")
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning("SYNC_WEEKS_BACK=%s — не число, синкаю 4 недели назад",
                       raw)
        return 4


def last_current_next_weeks(today: date | None = None) -> list[tuple[int, int]]:
    """Прошлые `SYNC_WEEKS_BACK` недель, текущая и следующая."""
    today = today or date.today()
    return [year_and_week(today + timedelta(weeks=offset))
            for offset in range(-_sync_weeks_back(), 2)]


def _token_saver(account_id):
    """Сохраняет обновлённую пару токенов аккаунта в БД."""
    async def save(access_token: str, refresh_token: str) -> None:
        async with SessionLocal() as session:
            await save_account_tokens(
                session, account_id, access_token, refresh_token)
    return save


_warned_config: set[tuple] = set()


def _warn_config_once(key: tuple, message: str, *args) -> None:
    if key in _warned_config:
        return
    _warned_config.add(key)
    logger.warning(message, *args)


async def _check_group_schedules(routes_by_group: dict, subject_names: dict[int, str], check_missing_routes: bool) -> None:
    """Пишет WARNING о расхождениях маршрутов аккаунтов и расписания групп."""
    async with SessionLocal() as session:
        for group_id, routed in routes_by_group.items():
            group = await get_group(session, group_id)
            if group is None:
                continue
            scheduled = set(await get_group_subject_ids(session, group_id))
            for subject_id in sorted(routed - scheduled):
                _warn_config_once(
                    ("route", group_id, subject_id),
                    "группа «%s»: предмет «%s» маршрутизирован, но в "
                    "расписании группы его нет — в боте ДЗ не покажется",
                    group.title, subject_names.get(subject_id, subject_id))
            if not check_missing_routes:
                continue
            for subject_id in sorted(scheduled - routed):
                _warn_config_once(
                    ("schedule", group_id, subject_id),
                    "группа «%s»: предмет «%s» есть в расписании, но "
                    "маршрута от аккаунта нет — ДЗ по нему не загрузятся",
                    group.title, subject_names.get(subject_id, subject_id))


_WEEKDAYS = ("", "понедельник", "вторник", "среда", "четверг",
             "пятница", "суббота", "воскресенье")


async def _check_schedule_slots(session: AsyncSession, class_, groups) -> None:
    """Один слот расписания не может вести больше одной группы.

    `get_schedule_for_day` оставляет на номер урока один предмет, поэтому
    урок второй группы с тем же (день, номер) в боте не покажется. Группы
    одного `slot` взаимоисключающие — для них это норма (Английский 1 и 2),
    а остальные пары ученик может выбрать одновременно.
    """
    slots = {group.id: await get_group_schedule_slots(session, group.id)
             for group in groups}
    for index, first in enumerate(groups):
        for second in groups[index + 1:]:
            if first.slot is not None and first.slot == second.slot:
                continue
            overlap = set(slots[first.id]) & set(slots[second.id])
            for weekday, lesson_number in sorted(overlap):
                day_name = (_WEEKDAYS[weekday] if 0 < weekday < len(_WEEKDAYS)
                            else str(weekday))
                _warn_config_once(
                    ("group-slot", first.id, second.id, weekday, lesson_number),
                    "класс «%s»: у «%s» и «%s» урок в один слот (%s, %d-й) — "
                    "в дне покажется только один",
                    class_.title, first.title, second.title, day_name,
                    lesson_number)


async def _check_group_config(subject_names: dict[int, str]) -> None:
    """Проверяет общую группу: принадлежит классу и не дублирует предметы."""
    async with SessionLocal() as session:
        for class_ in await get_classes_with_groups(session):
            groups = list(class_.groups)
            await _check_schedule_slots(session, class_, groups)
            if class_.common_group_id is None:
                continue
            group_ids = {group.id for group in groups}
            if class_.common_group_id not in group_ids:
                _warn_config_once(
                    ("common-missing", class_.id),
                    "класс «%s»: общая группа не принадлежит этому классу",
                    class_.title)
                continue
            common_subjects = await get_group_all_subject_ids(
                session, class_.common_group_id)
            for group in groups:
                if group.id == class_.common_group_id:
                    continue
                overlap = common_subjects & await get_group_all_subject_ids(
                    session, group.id)
                for subject_id in sorted(overlap):
                    _warn_config_once(
                        ("common-overlap", class_.id, group.id, subject_id),
                        "класс «%s»: предмет «%s» есть и в общей группе, "
                        "и в «%s» — урок удвоится",
                        class_.title,
                        subject_names.get(subject_id, subject_id),
                        group.title)


async def sync_weeks(weeks: list[tuple[int, int]] | None = None, prepare: bool = True, only_diary_id: int | None = None) -> list[homeworks.Homework]:
    weeks = weeks or last_current_next_weeks()
    names = ", ".join(f"{year}-W{week:02d}" for year, week in weeks)
    logger.info("синк недель: %s", names)
    started = time.monotonic()

    async with SessionLocal() as session:
        accounts = [
            (account.id, account.title, account.diary_id,
             account.access_token, account.refresh_token)
            for account in await get_accounts(session)
        ]
        subject_ids = await get_subject_ids_by_name(session)
        subject_names = await get_subject_names(session)

    await _check_group_config(subject_names)

    if only_diary_id is not None:
        accounts = [a for a in accounts if a[2] == only_diary_id]
        if not accounts:
            logger.warning("аккаунт с diary_id=%s не найден", only_diary_id)
    if not accounts:
        logger.warning("нет аккаунтов — синхронизировать нечего")
        return []

    # Одно ДЗ может прийти из нескольких аккаунтов: готовим его один раз.
    new_homeworks: dict[int, homeworks.Homework] = {}
    routes_by_group = defaultdict(set)
    failed = 0
    duplicates_total = 0
    network_failures: list[tuple[str, Exception]] = []
    async with ClientSession() as http_session:
        for account_id, title, diary_id, access_token, refresh_token in accounts:
            if not diary_id:
                logger.warning("аккаунт %s: не привязан к дневнику", title)
                continue
            if not access_token or not refresh_token:
                logger.warning("аккаунт %s: нет токенов", title)
                continue
            try:
                async with SessionLocal() as db_session:
                    routes = await get_account_routes(db_session, account_id)
                    if not routes:
                        logger.warning("аккаунт %s: нет маршрутов предметов",
                                       title)
                        continue
                    for subject_id, group in routes.items():
                        routes_by_group[group.id].add(subject_id)
                    tkn = Token(access_token, refresh_token,
                                _token_saver(account_id))
                    added = 0
                    duplicates = 0
                    for year, week in weeks:
                        homs, week_duplicates = await write_new_data(
                            year, week, tkn, http_session, db_session,
                            title, diary_id, routes, subject_ids)
                        added += len(homs)
                        duplicates += week_duplicates
                        new_homeworks.update((hw.id, hw) for hw in homs)
                    duplicates_total += duplicates
                    logger.info("аккаунт %s: новых ДЗ %d", title, added)
            except Exception as error:
                failed += 1
                if _is_network_error(error):
                    # Обрыв сети или 5xx дневника — не баг синка: полный
                    # трейсбек на каждый аккаунт каждые 20 минут забивал лог.
                    network_failures.append((title, error))
                else:
                    logger.exception("аккаунт %s: синк не удался", title)

    if network_failures:
        titles = ", ".join(title for title, _ in network_failures)
        logger.warning("нет связи с дневником (аккаунты: %s): %s",
                       titles, network_failures[0][1])

    if routes_by_group:
        try:
            await _check_group_schedules(
                routes_by_group, subject_names,
                check_missing_routes=only_diary_id is None)
        except Exception:
            # Проверка справочников не должна мешать подготовке уже
            # скачанных ДЗ — это диагностика, а не часть синка.
            logger.exception("проверка маршрутов и расписания не удалась")

    homs = list(new_homeworks.values())
    logger.info("синк недель %s: аккаунтов %d (ошибок %d), новых ДЗ %d, "
                "дублей %d, %.1f с",
                names, len(accounts), failed, len(homs), duplicates_total,
                time.monotonic() - started)

    if prepare:
        for homework in homs:
            try:
                await prepare_homework(homework.id)
            except Exception:
                # Одно сломанное ДЗ не должно оставлять без задач остальные.
                # exception() пишет и трейсбек — по нему видно, где упало.
                logger.exception("ДЗ %d: подготовка не удалась", homework.id)
    return homs


if __name__ == "__main__":
    import argparse

    from logging_setup import setup_logging

    parser = argparse.ArgumentParser(description="Загрузка ДЗ из дневника")
    parser.add_argument(
        "--week", type=int, action="append",
        help="номер недели; можно повторять. По умолчанию — "
             "SYNC_WEEKS_BACK прошлых недель, текущая и следующая")
    parser.add_argument(
        "--year", type=int,
        help="ISO-год для --week (по умолчанию текущий)")
    parser.add_argument(
        "--no-prepare", action="store_true",
        help="только загрузить ДЗ, без подготовки задач через ИИ")
    parser.add_argument(
        "--account", type=int,
        help="diary_id одного аккаунта; по умолчанию — все")
    args = parser.parse_args()
    if args.week:
        year = args.year or date.today().isocalendar()[0]
        weeks = [(year, week) for week in args.week]
    else:
        weeks = None
    setup_logging()
    asyncio.run(sync_weeks(weeks, prepare=not args.no_prepare,
                           only_diary_id=args.account))
