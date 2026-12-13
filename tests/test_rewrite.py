import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.crud.main import rewrite_homework_tasks
from db.models import classes, homework_tasks, homeworks, study_groups, subjects
from db.models.homework_tasks import TaskStatus
from db.session import engine

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def session():
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
                bind=connection, join_transaction_mode="create_savepoint",
                expire_on_commit=False) as session:
            yield session
        await transaction.rollback()
    await engine.dispose()


async def make_homework(session):
    suffix = uuid.uuid4().hex[:8]
    class_ = classes.Class(title=f"rewrite-{suffix}")
    session.add(class_)
    await session.flush()
    group = study_groups.StudyGroup(
        class_id=class_.id, title=f"group-{suffix}", selectable=True)
    session.add(group)
    subject_id = (await session.execute(
        select(subjects.Subject.id).limit(1))).scalar_one_or_none()
    if subject_id is None:
        pytest.skip("в БД нет ни одного предмета")
    await session.flush()
    homework = homeworks.Homework(
        kiasuo_id=uuid.uuid4().int % 10**9, subject_id=subject_id,
        group_id=group.id, text="task", check_at=date.today())
    session.add(homework)
    await session.flush()
    return homework


async def test_force_keeps_solution_for_same_instruction(session):
    homework = await make_homework(session)
    old = homework_tasks.HomeworkTask(
        homework_id=homework.id, instruction="Решить №5",
        status=TaskStatus.READY, targets=["5"], solution="x = 5")
    session.add(old)
    await session.commit()

    new = homework_tasks.HomeworkTask(
        instruction="решить №5.", status=TaskStatus.READY, targets=["5"])
    assert await rewrite_homework_tasks(session, homework.id, [new],
                                        force=True)
    assert new.solution == "x = 5"


async def test_force_does_not_transfer_solution_to_other_task(session):
    homework = await make_homework(session)
    old = homework_tasks.HomeworkTask(
        homework_id=homework.id, instruction="Решить №5",
        status=TaskStatus.READY, targets=["5"], solution="x = 5")
    session.add(old)
    await session.commit()

    new = homework_tasks.HomeworkTask(
        instruction="Решить №7", status=TaskStatus.READY, targets=["7"])
    await rewrite_homework_tasks(session, homework.id, [new], force=True)
    assert new.solution is None
