from pathlib import Path
from db.crud.main import get_account_routes, get_accounts, get_homeworks_by_kiasuo_ids, get_subject_ids_by_name, save_account_tokens, write_homeworks
from net.schemas import ScheduleResponse, Lesson, Homework
from dotenv import load_dotenv
import asyncio
from aiohttp import ClientSession
from db.session import SessionLocal
from db.models import homeworks, homework_files, homework_links, schedule, subjects, homework_tasks
import logging
import os
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import date, timedelta
from ai.prepare import prepare_homework
from file_handling.main import HOMEWORK_DIR
import re
import time
load_dotenv()

logger = logging.getLogger(__name__)


url_refresh = "https://diaryapi.kiasuo.ru/diary/refresh"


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
            continue
        subject_id = subject_ids.get(sub.subject)
        if subject_id is None:
            continue
        hom = homeworks.Homework(
            kiasuo_id=h.id, subject_id=subject_id, text=h.text,
            lesson_date=sub.lesson_date, check_at=h.check_at)
        uniq = (hom.subject_id, hom.lesson_date, hom.check_at, hom.text.lower(), tuple(
            sorted(f.title for f in h.files)), tuple(sorted(l.url for l in h.links)))
        if uniq in unique_homeworks:
            continue
        unique_homeworks.add(uniq)
        homs.append(hom)
        for file in h.files:
            fl = homework_files.HomeworkFile(url=file.url, title=file.title)
            hom.homework_files.append(fl)
        for link in h.links:
            lk = homework_links.HomeworkLink(url=link.url, title=link.title)
            hom.homework_links.append(lk)
    return homs


async def write_new_data(year: int, week: int, token: Token, http_session: ClientSession, db_session: AsyncSession, account, routes):
    """Догружает неделю аккаунта: новые ДЗ добавляет, у старых обновляет даты и текст.

    `routes` — маршруты аккаунта (предмет -> группа): ДЗ получает ту группу,
    в которую попал его предмет. Предмет без маршрута пропускается: иначе
    урок исчез бы из бота молча или попал не туда.
    """
    subject_ids = await get_subject_ids_by_name(db_session)
    data_from_api = await get_homework_for_week(
        year, week, token, http_session, subject_ids, account.diary_id)
    data_from_api_dict = {d.kiasuo_id: d for d in data_from_api}
    existing = await get_homeworks_by_kiasuo_ids(
        db_session, data_from_api_dict)
    unrouted: set[int] = set()
    group_titles = {group.id: group.title for group in routes.values()}
    for kiasuo_id, homework in existing.items():
        api_homework = data_from_api_dict[kiasuo_id]
        # Даты в дневнике правят задним числом, поэтому перезаписываем
        # их при каждой синхронизации недели.
        homework.lesson_date = api_homework.lesson_date
        homework.check_at = api_homework.check_at
        homework.text = api_homework.text
        group = routes.get(homework.subject_id)
        if group is None:
            unrouted.add(homework.subject_id)
            continue
        if homework.group_id != group.id:
            # Одно kiasuo_id пришло из двух аккаунтов, а маршруты разошлись.
            # Молча переносить нельзя: тогда ДЗ пропадёт у прежней группы.
            logger.warning(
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
        logger.warning("аккаунт %s: для предмета %d нет маршрута, ДЗ пропущены",
                       account.title, subject_id)
    await write_homeworks(homs, db_session, http_session)
    return homs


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


def last_current_next_weeks(today: date | None = None) -> list[tuple[int, int]]:
    today = today or date.today()
    return [year_and_week(today + timedelta(weeks=offset))
            for offset in (-1, 0, 1)]


def _token_saver(account_id):
    """Сохраняет обновлённую пару токенов аккаунта в БД."""
    async def save(access_token: str, refresh_token: str) -> None:
        async with SessionLocal() as session:
            await save_account_tokens(
                session, account_id, access_token, refresh_token)
    return save


async def sync_weeks(weeks: list[tuple[int, int]] | None = None, prepare: bool = True) -> list[homeworks.Homework]:
    weeks = weeks or last_current_next_weeks()
    names = ", ".join(f"{year}-W{week:02d}" for year, week in weeks)
    logger.info("синк недель: %s", names)
    started = time.monotonic()

    # Одно ДЗ может прийти из нескольких аккаунтов: готовим его один раз.
    new_homeworks: dict[int, homeworks.Homework] = {}
    async with ClientSession() as http_session:
        async with SessionLocal() as db_session:
            accounts = await get_accounts(db_session)
            if not accounts:
                logger.warning("нет аккаунтов — синхронизировать нечего")
            for account in accounts:
                if not account.diary_id:
                    logger.warning("аккаунт %s: не привязан к дневнику",
                                   account.title)
                    continue
                if not account.access_token or not account.refresh_token:
                    logger.warning("аккаунт %s: нет токенов", account.title)
                    continue
                routes = await get_account_routes(db_session, account.id)
                if not routes:
                    logger.warning("аккаунт %s: нет маршрутов предметов",
                                   account.title)
                    continue
                tkn = Token(account.access_token, account.refresh_token,
                            _token_saver(account.id))
                for year, week in weeks:
                    homs = await write_new_data(
                        year, week, tkn, http_session, db_session,
                        account, routes)
                    new_homeworks.update((hw.id, hw) for hw in homs)

    homs = list(new_homeworks.values())
    logger.info("синк недель %s: новых ДЗ %d, %.1f с",
                names, len(homs), time.monotonic() - started)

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
        help="номер недели; можно повторять. По умолчанию — прошлая, текущая и следующая")
    parser.add_argument(
        "--year", type=int,
        help="ISO-год для --week (по умолчанию текущий)")
    parser.add_argument(
        "--no-prepare", action="store_true",
        help="только загрузить ДЗ, без подготовки задач через ИИ")
    args = parser.parse_args()
    if args.week:
        year = args.year or date.today().isocalendar()[0]
        weeks = [(year, week) for week in args.week]
    else:
        weeks = None
    setup_logging()
    asyncio.run(sync_weeks(weeks, prepare=not args.no_prepare))
