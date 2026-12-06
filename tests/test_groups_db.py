import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.crud.main import (get_effective_group_ids, get_homework_file_for_groups,
                          get_homework_task_for_groups, get_user_group_ids,
                          set_user_class, toggle_user_group)
from db.models import (classes, homework_files, homework_tasks, homeworks,
                       study_groups, subjects, users)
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


async def make_class(session, prefix):
    suffix = uuid.uuid4().hex[:8]
    class_ = classes.Class(title=f"{prefix}-{suffix}")
    session.add(class_)
    await session.flush()
    groups = {}
    for title, slot in (("common", None), ("english-1", "english"),
                        ("english-2", "english"), ("profile-1", "profile"),
                        ("profile-2", "profile")):
        group = study_groups.StudyGroup(
            class_id=class_.id, title=f"{title}-{suffix}", slot=slot,
            selectable=True)
        session.add(group)
        groups[title] = group
    await session.flush()
    class_.common_group_id = groups["common"].id
    await session.commit()
    return class_, groups


async def make_user(session, class_id):
    user = users.User(tg_id=uuid.uuid4().int % 10**12, class_id=class_id)
    session.add(user)
    await session.commit()
    return user


async def test_toggle_replaces_same_slot_and_keeps_other_slots(session):
    class_, groups = await make_class(session, "toggle")
    other_class, other_groups = await make_class(session, "other")
    user = await make_user(session, class_.id)

    await toggle_user_group(session, user.id, groups["english-1"].id)
    assert await get_user_group_ids(session, user.id) == [
        groups["english-1"].id]

    await toggle_user_group(session, user.id, groups["english-2"].id)
    assert await get_user_group_ids(session, user.id) == [
        groups["english-2"].id]

    await toggle_user_group(session, user.id, groups["profile-1"].id)
    assert set(await get_user_group_ids(session, user.id)) == {
        groups["english-2"].id, groups["profile-1"].id}

    await toggle_user_group(session, user.id, class_.common_group_id)
    assert set(await get_user_group_ids(session, user.id)) == {
        groups["english-2"].id, groups["profile-1"].id}

    await toggle_user_group(session, user.id, other_groups["profile-1"].id)
    assert set(await get_user_group_ids(session, user.id)) == {
        groups["english-2"].id, groups["profile-1"].id}


async def test_effective_groups_include_common_group(session):
    class_, groups = await make_class(session, "effective")
    user = await make_user(session, class_.id)
    await toggle_user_group(session, user.id, groups["english-1"].id)

    assert set(await get_effective_group_ids(session, user.id)) == {
        class_.common_group_id, groups["english-1"].id}


async def test_class_switch_clears_selected_groups(session):
    class_, groups = await make_class(session, "switch")
    other_class, _ = await make_class(session, "switch-other")
    user = await make_user(session, class_.id)
    await toggle_user_group(session, user.id, groups["english-1"].id)

    await set_user_class(session, user.id, other_class.id)

    assert await get_user_group_ids(session, user.id) == []


async def test_closed_group_cannot_be_selected(session):
    class_, groups = await make_class(session, "locked")
    user = await make_user(session, class_.id)
    locked = await session.get(
        study_groups.StudyGroup, groups["profile-1"].id)
    locked.selectable = False
    await session.commit()

    assert await toggle_user_group(session, user.id, locked.id) is False
    assert await get_user_group_ids(session, user.id) == []


async def test_closed_group_gives_no_lessons_even_if_selected(session):
    class_, groups = await make_class(session, "closed-later")
    user = await make_user(session, class_.id)
    await toggle_user_group(session, user.id, groups["english-1"].id)

    group = await session.get(
        study_groups.StudyGroup, groups["english-1"].id)
    group.selectable = False
    await session.commit()

    assert await get_effective_group_ids(session, user.id) == [
        class_.common_group_id]


async def test_task_and_file_access_follow_homework_group(session):
    class_, groups = await make_class(session, "access")
    user = await make_user(session, class_.id)
    subject_id = (await session.execute(
        select(subjects.Subject.id).limit(1))).scalar_one_or_none()
    if subject_id is None:
        pytest.skip("в БД нет ни одного предмета")

    homework = homeworks.Homework(
        kiasuo_id=uuid.uuid4().int % 10**9, subject_id=subject_id,
        group_id=groups["english-1"].id, text="task",
        check_at=date.today())
    session.add(homework)
    await session.flush()
    task = homework_tasks.HomeworkTask(
        homework_id=homework.id, instruction="task", status=TaskStatus.READY)
    session.add(task)
    await session.flush()
    homework_file = homework_files.HomeworkFile(
        homework_id=homework.id, url="/file", title="file.txt")
    session.add(homework_file)
    await session.commit()

    assert await get_homework_task_for_groups(
        session, task.id, [groups["english-1"].id]) is not None
    assert await get_homework_task_for_groups(
        session, task.id, [groups["common"].id]) is None
    assert await get_homework_task_for_groups(
        session, task.id, [groups["english-2"].id]) is None

    assert await get_homework_file_for_groups(
        session, homework_file.id, [groups["english-1"].id]) is not None
    assert await get_homework_file_for_groups(
        session, homework_file.id, [groups["english-2"].id]) is None
