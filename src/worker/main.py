"""Фоновое пополнение дневника: синк недель и подготовка новых ДЗ.

Отдельный процесс, бот его не запускает и не ждёт: оба смотрят в одну БД.
Запуск: cd src; python -m worker.main
Разовый синк: python -m worker.main --once
"""

import argparse
import asyncio
import logging
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text

from db.session import engine
from logging_setup import setup_logging
from net.main import sync_weeks

logger = logging.getLogger(__name__)

SYNC_INTERVAL_MINUTES = 20
WORKING_START_HOUR = 7
WORKING_END_HOUR = 22

# Ключ advisory-локи в Postgres: воркер должен быть один. Два процесса
# синкали бы одни и те же ДЗ и дважды платили за подготовку.
WORKER_LOCK_KEY = 55169001


async def acquire_worker_lock():
    """Берёт блокировку в БД. Возвращает соединение или None, если воркер уже идёт.

    Advisory-лок живёт на соединении: пока оно открыто, второй экземпляр
    получает отказ. При падении процесса Postgres снимает лок сам.
    """
    connection = await engine.connect()
    locked = (await connection.execute(
        text("select pg_try_advisory_lock(:key)"),
        {"key": WORKER_LOCK_KEY},
    )).scalar()
    # session-level лок переживает commit, а соединение остаётся за нами
    await connection.commit()
    if not locked:
        await connection.close()
        return None
    return connection


async def run_sync(diary_id: int | None = None) -> None:
    try:
        await sync_weeks(only_diary_id=diary_id)
    except Exception:
        logger.exception("синк недель не удался")


def build_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    now = datetime.now()
    job_kwargs = {}
    if WORKING_START_HOUR <= now.hour <= WORKING_END_HOUR:
        # После перезапуска не ждём целый интервал.
        job_kwargs["next_run_time"] = now
    scheduler.add_job(
        run_sync,
        CronTrigger(
            minute=f"*/{SYNC_INTERVAL_MINUTES}",
            hour=f"{WORKING_START_HOUR}-{WORKING_END_HOUR}",
        ),
        id="sync_weeks",
        # Пока идёт один прогон, второй не начинается: синк и подготовка
        # ходят в одну БД и готовили бы одни ДЗ дважды.
        max_instances=1,
        # Если компьютер спал и тик пропущен — не догонять все пропуски,
        # а сделать один прогон.
        coalesce=True,
        misfire_grace_time=300,
        **job_kwargs,
    )
    return scheduler


async def main(once: bool = False, account: int | None = None) -> None:
    setup_logging("worker")
    lock = await acquire_worker_lock()
    if lock is None:
        # Второй экземпляр готовил бы те же ДЗ заново — это не ошибка, но
        # в логе должно быть видно, почему процесс сразу вышел.
        logger.warning("воркер уже запущен: второй экземпляр не нужен")
        return

    scheduler = None
    try:
        if once:
            logger.info("разовый синк (--once)")
            await run_sync(account)
            return

        scheduler = build_scheduler()
        scheduler.start()
        logger.info("воркер запущен: синк каждые %d мин, часы %d-%d",
                    SYNC_INTERVAL_MINUTES, WORKING_START_HOUR, WORKING_END_HOUR)
        # start() не блокирует: держим цикл живым, пока процесс не остановят.
        await asyncio.Event().wait()
    finally:
        if scheduler is not None:
            scheduler.shutdown()
            logger.info("воркер остановлен")
        await lock.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Фоновый синк дневника")
    parser.add_argument(
        "--once", action="store_true",
        help="сделать один синк и выйти (без расписания)")
    parser.add_argument(
        "--account", type=int,
        help="diary_id одного аккаунта; по умолчанию — все")
    args = parser.parse_args()
    asyncio.run(main(once=args.once, account=args.account))
