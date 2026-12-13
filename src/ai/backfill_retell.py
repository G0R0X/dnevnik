"""Разовая переподготовка старых not_solvable-задач в пересказ.

Задачи вида «прочитать §11» раньше сохранялись нерешаемыми: guard в
`prepare_homework` не перечитывает ДЗ с задачами, поэтому сами они не
исправятся. Скрипт берёт not_solvable с известными параграфами и учебником,
считает страницы по `structure.json` (без ИИ) и ставит `retell`.

    python -m ai.backfill_retell --dry-run   # только список
    python -m ai.backfill_retell             # записать
"""

import argparse
import asyncio
import logging

from sqlalchemy import select

from db.crud.main import get_homework_textbook_path
from db.models import homework_tasks
from db.models.homework_tasks import TaskStatus
from db.session import SessionLocal
from file_handling.main import get_pages_for_paragraphs
from logging_setup import setup_logging

logger = logging.getLogger(__name__)


async def backfill(dry_run: bool = False) -> int:
    async with SessionLocal() as session:
        tasks = (await session.execute(
            select(homework_tasks.HomeworkTask).where(
                homework_tasks.HomeworkTask.status == TaskStatus.NOT_SOLVABLE)
        )).scalars().all()

        changed = 0
        for task in tasks:
            paragraphs = [int(p) for p in (task.textbook_paragraphs or [])
                          if str(p).strip().isdigit()]
            if not paragraphs or task.solution:
                continue
            textbook_path = await get_homework_textbook_path(
                session, task.homework_id)
            if not textbook_path:
                continue
            pages = get_pages_for_paragraphs(
                textbook_path, paragraphs, include_next_page=False)
            if not pages:
                continue

            changed += 1
            logger.info("задача %d (ДЗ %d): §%s → пересказ, страницы %s",
                        task.id, task.homework_id,
                        ", ".join(str(p) for p in paragraphs), pages)
            if not dry_run:
                task.status = TaskStatus.RETELL
                task.textbook_pages = pages
                task.targets = None

        if dry_run:
            logger.info("пересказов найдено: %d, ничего не меняю", changed)
        else:
            await session.commit()
            logger.info("пересказов записано: %d", changed)
    return changed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Перевести старые not_solvable с параграфами в пересказ")
    parser.add_argument(
        "--dry-run", action="store_true", help="только показать список")
    args = parser.parse_args()
    setup_logging()
    asyncio.run(backfill(dry_run=args.dry_run))
