import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.crud.main import (count_solution_revisions, finish_solution_revision,
                          get_solution_revision, get_solution_revisions,
                          start_solution_revision)
from db.models import (classes, homework_tasks, homeworks, solution_revisions,
                       study_groups, subjects)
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


async def make_task(session, title):
    suffix = uuid.uuid4().hex[:8]
    class_ = classes.Class(title=f"{title}-{suffix}")
    session.add(class_)
    await session.flush()
    group = study_groups.StudyGroup(
        class_id=class_.id, title=f"group-{suffix}", selectable=True)
    session.add(group)
    await session.flush()
    subject_id = (await session.execute(
        select(subjects.Subject.id).limit(1))).scalar_one_or_none()
    if subject_id is None:
        pytest.skip("в БД нет ни одного предмета")
    homework = homeworks.Homework(
        kiasuo_id=uuid.uuid4().int % 10**9, subject_id=subject_id,
        group_id=group.id, text="task", check_at=date.today())
    session.add(homework)
    await session.flush()
    task = homework_tasks.HomeworkTask(
        homework_id=homework.id, instruction="task", status=TaskStatus.READY)
    session.add(task)
    await session.commit()
    return task


async def test_revision_is_started_empty_and_filled_after_answer(session):
    task = await make_task(session, "revision")
    revision = await start_solution_revision(session, task.id, 42, "короче")

    stored = await get_solution_revision(session, revision.id, 42, task.id)
    assert stored is not None
    assert stored.comment == "короче"
    assert stored.answer is None

    await finish_solution_revision(session, revision.id, "готовый ответ")
    stored = await get_solution_revision(session, revision.id, 42, task.id)
    assert stored.answer == "готовый ответ"


async def test_revision_of_another_user_or_task_is_invisible(session):
    task = await make_task(session, "revision-own")
    other = await make_task(session, "revision-other")
    revision = await start_solution_revision(session, task.id, 42, "короче")
    await finish_solution_revision(session, revision.id, "ответ")

    assert await get_solution_revision(session, revision.id, 43, task.id) is None
    assert await get_solution_revision(
        session, revision.id, 42, other.id) is None


async def test_revision_limit_counts_only_the_last_day(session):
    task = await make_task(session, "revision-limit")
    now = datetime.now(timezone.utc)
    for _ in range(5):
        await start_solution_revision(session, task.id, 42, "короче")
    old = solution_revisions.SolutionRevision(
        task_id=task.id, user_id=42, comment="старое",
        created_at=now - timedelta(days=2))
    session.add(old)
    await session.commit()

    assert await count_solution_revisions(
        session, 42, task.id, now - timedelta(hours=24)) == 5
    assert await count_solution_revisions(
        session, 42, task.id, now - timedelta(days=3)) == 6
    assert await count_solution_revisions(
        session, 43, task.id, now - timedelta(hours=24)) == 0


async def test_revisions_disappear_with_the_task(session):
    task = await make_task(session, "revision-cascade")
    revision = await start_solution_revision(session, task.id, 42, "короче")
    await session.delete(await session.get(homework_tasks.HomeworkTask, task.id))
    await session.commit()

    assert await get_solution_revision(session, revision.id, 42, task.id) is None


async def test_history_lists_own_revisions_newest_first(session):
    task = await make_task(session, "revision-history")
    first = await start_solution_revision(session, task.id, 42, "короче")
    await start_solution_revision(session, task.id, 43, "чужая")
    third = await start_solution_revision(session, task.id, 42, "подробнее")

    revisions = await get_solution_revisions(session, 42, task.id)

    assert [r.id for r in revisions] == [third.id, first.id]

    limited = await get_solution_revisions(session, 42, task.id, limit=1)
    assert [r.id for r in limited] == [third.id]
    assert await get_solution_revisions(session, 44, task.id) == []
