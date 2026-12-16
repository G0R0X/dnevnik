from collections import defaultdict
import asyncio
import re
import uuid
from sqlalchemy.ext.asyncio import AsyncSession
from db.models import account_subjects, accounts, classes, group_textbooks, homeworks, homework_files, homework_links, homework_tasks, schedule, solution_revisions, study_groups, subjects, users
from db.models.homework_tasks import TaskStatus
from sqlalchemy import select, and_, delete, func, or_
from sqlalchemy.orm import selectinload
from datetime import date, datetime
from aiohttp import ClientSession


async def write_homeworks(homs: list[homeworks.Homework], db_session: AsyncSession, http_session: ClientSession):
    from net.main import save_file
    files = []
    for hom in homs:
        for file in hom.homework_files:
            files.append(file)
        db_session.add(hom)
    await db_session.flush()
    for f in files:
        await save_file(f, http_session)
    await db_session.commit()


async def get_homeworks_by_kiasuo_ids(session: AsyncSession, kiasuo_ids) -> dict[int, homeworks.Homework]:
    ids = list(kiasuo_ids)
    if not ids:
        return {}
    # Вложения и ссылки нужны синку: он сверяет их с ответом API, а вне
    # сессии ленивая загрузка упала бы.
    result = await session.execute(
        select(homeworks.Homework)
        .options(
            selectinload(homeworks.Homework.homework_files),
            selectinload(homeworks.Homework.homework_links),
        )
        .where(homeworks.Homework.kiasuo_id.in_(ids))
    )
    return {hw.kiasuo_id: hw for hw in result.scalars().all()}


async def get_classes(session: AsyncSession) -> list[classes.Class]:
    result = await session.execute(
        select(classes.Class).order_by(classes.Class.title)
    )
    return list(result.scalars().all())


async def get_classes_with_groups(session: AsyncSession) -> list[classes.Class]:
    result = await session.execute(
        select(classes.Class)
        .options(selectinload(classes.Class.groups))
        .order_by(classes.Class.title)
    )
    return list(result.scalars().all())


async def get_class(session: AsyncSession, class_id: uuid.UUID) -> classes.Class | None:
    result = await session.execute(
        select(classes.Class)
        .options(selectinload(classes.Class.common_group))
        .where(classes.Class.id == class_id)
    )
    return result.scalar_one_or_none()


async def get_class_groups(session: AsyncSession, class_id: uuid.UUID) -> list[study_groups.StudyGroup]:
    result = await session.execute(
        select(study_groups.StudyGroup)
        .where(study_groups.StudyGroup.class_id == class_id)
        .order_by(study_groups.StudyGroup.title)
    )
    return list(result.scalars().all())


async def get_group(session: AsyncSession, group_id: uuid.UUID) -> study_groups.StudyGroup | None:
    result = await session.execute(
        select(study_groups.StudyGroup)
        .options(selectinload(study_groups.StudyGroup.class_))
        .where(study_groups.StudyGroup.id == group_id)
    )
    return result.scalar_one_or_none()


async def get_accounts(session: AsyncSession) -> list[accounts.Account]:
    result = await session.execute(
        select(accounts.Account).order_by(accounts.Account.title)
    )
    return list(result.scalars().all())


async def get_account_routes(session: AsyncSession, account_id: uuid.UUID) -> dict[int, study_groups.StudyGroup]:
    result = await session.execute(
        select(account_subjects.AccountSubject)
        .options(selectinload(account_subjects.AccountSubject.group))
        .where(account_subjects.AccountSubject.account_id == account_id)
    )
    return {route.subject_id: route.group for route in result.scalars()}


async def set_account_route(session: AsyncSession, account_id: uuid.UUID, subject_id: int, group_id: uuid.UUID) -> None:
    route = await session.get(
        account_subjects.AccountSubject, (account_id, subject_id))
    if route is None:
        session.add(account_subjects.AccountSubject(
            account_id=account_id, subject_id=subject_id, group_id=group_id))
    else:
        route.group_id = group_id
    await session.commit()


async def delete_account_route(session: AsyncSession, account_id: uuid.UUID, subject_id: int) -> None:
    route = await session.get(
        account_subjects.AccountSubject, (account_id, subject_id))
    if route is None:
        return
    await session.delete(route)
    await session.commit()


async def save_account_tokens(session: AsyncSession, account_id: uuid.UUID, access_token: str, refresh_token: str) -> None:
    account = await session.get(accounts.Account, account_id)
    if account is None:
        return
    account.access_token = access_token
    account.refresh_token = refresh_token
    await session.commit()


async def get_group_subject_ids(session: AsyncSession, group_id: uuid.UUID) -> list[int]:
    result = await session.execute(
        select(schedule.Schedule.subject_id)
        .where(schedule.Schedule.group_id == group_id)
        .distinct()
        .order_by(schedule.Schedule.subject_id)
    )
    return list(result.scalars().all())


async def get_group_schedule_slots(session: AsyncSession, group_id: uuid.UUID) -> dict[tuple[int, int], int]:
    """Слоты расписания группы: (день недели, номер урока) -> предмет."""
    result = await session.execute(
        select(schedule.Schedule.weekday, schedule.Schedule.lesson_number,
               schedule.Schedule.subject_id)
        .where(schedule.Schedule.group_id == group_id)
    )
    return {(weekday, lesson_number): subject_id
            for weekday, lesson_number, subject_id in result}


async def get_group_all_subject_ids(session: AsyncSession, group_id: uuid.UUID) -> set[int]:
    schedule_ids = set(await get_group_subject_ids(session, group_id))
    textbook_ids = set((await session.execute(
        select(group_textbooks.GroupTextbook.subject_id)
        .where(group_textbooks.GroupTextbook.group_id == group_id)
    )).scalars().all())
    route_ids = set((await session.execute(
        select(account_subjects.AccountSubject.subject_id)
        .where(account_subjects.AccountSubject.group_id == group_id)
    )).scalars().all())
    return schedule_ids | textbook_ids | route_ids


async def get_schedule_for_day(session: AsyncSession, weekday: int, group_ids: list[uuid.UUID]) -> list[int]:
    if not group_ids:
        return []
    result = await session.execute(
        select(schedule.Schedule.lesson_number,
               schedule.Schedule.subject_id)
        .where(and_(
            schedule.Schedule.group_id.in_(group_ids),
            schedule.Schedule.weekday == weekday,
        ))
        .order_by(schedule.Schedule.lesson_number)
    )
    subjects_by_slot: dict[int, int] = {}
    for lesson_number, subject_id in result:
        subjects_by_slot.setdefault(lesson_number, subject_id)
    return list(subjects_by_slot.values())


async def get_user_by_tg_id(session: AsyncSession, tg_id: int) -> users.User | None:
    result = await session.execute(
        select(users.User).where(users.User.tg_id == tg_id)
    )
    return result.scalar_one_or_none()


async def get_or_create_user(session: AsyncSession, tg_id: int) -> users.User:
    user = await get_user_by_tg_id(session, tg_id)
    if user is not None:
        return user
    user = users.User(tg_id=tg_id)
    session.add(user)
    await session.commit()
    return user


async def set_user_class(session: AsyncSession, user_id: uuid.UUID, class_id: uuid.UUID) -> None:
    """Меняет класс. Группы принадлежат классу, поэтому при смене сбрасываются."""
    result = await session.execute(
        select(users.User)
        .options(selectinload(users.User.groups))
        .where(users.User.id == user_id)
    )
    user = result.scalar_one_or_none()
    if user is None or user.class_id == class_id:
        return
    user.class_id = class_id
    user.groups = []
    await session.commit()


async def toggle_user_group(session: AsyncSession, user_id: uuid.UUID, group_id: uuid.UUID) -> bool:
    """Выбирает или снимает группу. False — группу выбрать нельзя."""
    result = await session.execute(
        select(users.User)
        .options(selectinload(users.User.groups))
        .where(users.User.id == user_id)
    )
    user = result.scalar_one_or_none()
    if user is None:
        return False
    group = await session.get(study_groups.StudyGroup, group_id)
    if group is None or group.class_id != user.class_id or not group.selectable:
        return False
    class_ = await session.get(classes.Class, user.class_id)
    if class_ is not None and class_.common_group_id == group.id:
        return False
    if group in user.groups:
        user.groups.remove(group)
    else:
        if group.slot is not None:
            user.groups = [g for g in user.groups if g.slot != group.slot]
        user.groups.append(group)
    await session.commit()
    return True


def selection_ready(groups: list[study_groups.StudyGroup], selected_ids: list[uuid.UUID]) -> bool:
    opened = [group for group in groups if group.selectable]
    slots = {group.slot for group in opened if group.slot is not None}
    chosen = {group.slot for group in opened
              if group.slot is not None and group.id in selected_ids}
    return slots <= chosen


async def get_user_group_ids(session: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    result = await session.execute(
        select(study_groups.StudyGroup.id)
        .join(users.User.groups)
        .where(users.User.id == user_id)
        .order_by(study_groups.StudyGroup.title)
    )
    return list(result.scalars().all())


async def get_effective_group_ids(session: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    """Выбранные открытые группы ученика плюс общая группа его класса."""
    user = await session.get(users.User, user_id)
    if user is None:
        return []
    ids = await get_user_group_ids(session, user_id)
    if user.class_id is None:
        return ids
    class_ = await get_class(session, user.class_id)
    if class_ is None:
        return ids
    common = class_.common_group_id
    if common is not None and common not in ids:
        ids.append(common)
    if not ids:
        return ids
    # Закрытая группа не даёт уроков, даже если её выбрали до закрытия;
    # общая группа работает всегда.
    result = await session.execute(
        select(study_groups.StudyGroup.id)
        .where(and_(
            study_groups.StudyGroup.id.in_(ids),
            or_(study_groups.StudyGroup.selectable,
                study_groups.StudyGroup.id == common),
        ))
    )
    opened = set(result.scalars().all())
    return [group_id for group_id in ids if group_id in opened]


async def get_group_textbook_path(session: AsyncSession, group_id: uuid.UUID, subject_id: int) -> str | None:
    result = await session.execute(
        select(group_textbooks.GroupTextbook.textbook_path)
        .where(and_(
            group_textbooks.GroupTextbook.group_id == group_id,
            group_textbooks.GroupTextbook.subject_id == subject_id,
        ))
    )
    return result.scalar_one_or_none()


async def set_group_textbook_path(session: AsyncSession, group_id: uuid.UUID, subject_id: int, textbook_path: str) -> None:
    textbook = await session.get(
        group_textbooks.GroupTextbook, (group_id, subject_id))
    if textbook is None:
        session.add(group_textbooks.GroupTextbook(
            group_id=group_id, subject_id=subject_id,
            textbook_path=textbook_path))
    else:
        textbook.textbook_path = textbook_path
    await session.commit()


async def delete_group_textbook(session: AsyncSession, group_id: uuid.UUID, subject_id: int) -> None:
    textbook = await session.get(
        group_textbooks.GroupTextbook, (group_id, subject_id))
    if textbook is None:
        return
    await session.delete(textbook)
    await session.commit()


async def get_homework_textbook_path(session: AsyncSession, homework_id: int, user_group_ids: list[uuid.UUID] | None = None) -> str | None:
    """Учебник группы, которой задано ДЗ."""
    query = (
        select(group_textbooks.GroupTextbook.textbook_path)
        .join(homeworks.Homework, and_(
            homeworks.Homework.group_id
            == group_textbooks.GroupTextbook.group_id,
            homeworks.Homework.subject_id
            == group_textbooks.GroupTextbook.subject_id,
        ))
        .where(homeworks.Homework.id == homework_id)
    )
    if user_group_ids is not None:
        query = query.where(homeworks.Homework.group_id.in_(user_group_ids))
    result = await session.execute(query)
    return result.scalar_one_or_none()


async def get_homeworks_without_tasks(session: AsyncSession, group_ids: list[uuid.UUID] | None = None, limit: int | None = None) -> list[homeworks.Homework]:
    has_tasks = (
        select(homework_tasks.HomeworkTask.id)
        .where(homework_tasks.HomeworkTask.homework_id
               == homeworks.Homework.id)
        .exists()
    )
    query = (
        select(homeworks.Homework)
        .where(~has_tasks)
        .order_by(homeworks.Homework.check_at, homeworks.Homework.id)
    )
    if group_ids is not None:
        query = query.where(homeworks.Homework.group_id.in_(group_ids))
    if limit is not None:
        query = query.limit(limit)
    result = await session.execute(query)
    return list(result.scalars().all())


async def get_homework_marks_for_day(session: AsyncSession, day: date, group_ids: list[uuid.UUID]) -> dict[int, dict[str, bool]]:
    query = select(homeworks.Homework).options(
        selectinload(homeworks.Homework.homework_files),
        selectinload(homeworks.Homework.homework_links),
    ).where(and_(
        homeworks.Homework.check_at == day,
        homeworks.Homework.group_id.in_(group_ids),
    ))
    result = await session.execute(query)
    marks = defaultdict(dict)
    for homework in result.scalars().all():
        if homework.text.strip():
            marks[homework.subject_id]["text"] = True
        if homework.homework_files:
            marks[homework.subject_id]["files"] = True
        if homework.homework_links:
            marks[homework.subject_id]["links"] = True
    return marks


async def get_homework_for_lesson(session: AsyncSession, day: date, subject_id: int, group_ids: list[uuid.UUID]) -> tuple[list[homeworks.Homework], list[homework_files.HomeworkFile], list[homework_links.HomeworkLink]]:
    query = select(homeworks.Homework).options(
        selectinload(homeworks.Homework.homework_files),
        selectinload(homeworks.Homework.homework_links),
    ).where(and_(
        homeworks.Homework.subject_id == subject_id,
        homeworks.Homework.check_at == day,
        homeworks.Homework.group_id.in_(group_ids),
    ))
    result = await session.execute(query)
    homeworks_lst = list(result.scalars().all())
    files = [file for homework in homeworks_lst
             for file in homework.homework_files]
    links = [link for homework in homeworks_lst
             for link in homework.homework_links]
    return homeworks_lst, files, links


async def write_homework_tasks(session: AsyncSession, task: homework_tasks.HomeworkTask):
    session.add(task)
    await session.commit()


async def get_homework(session: AsyncSession, homework_id: int) -> homeworks.Homework | None:
    result = await session.execute(
        select(homeworks.Homework).where(homeworks.Homework.id == homework_id)
    )
    return result.scalar_one_or_none()


async def get_subject(session: AsyncSession, subject_id: int) -> subjects.Subject | None:
    result = await session.execute(
        select(subjects.Subject).where(subjects.Subject.id == subject_id)
    )
    return result.scalar_one_or_none()


async def get_subject_names(session: AsyncSession) -> dict[int, str]:
    result = await session.execute(
        select(
            subjects.Subject.id,
            subjects.Subject.name_ru,
        )
    )
    return {subject_id: name_ru
            for subject_id, name_ru in result if name_ru}


async def get_subject_ids_by_name(session: AsyncSession) -> dict[str, int]:
    result = await session.execute(
        select(subjects.Subject.id, subjects.Subject.name_ru)
    )
    return {name_ru: subject_id
            for subject_id, name_ru in result if name_ru}


async def get_homework_file_for_groups(session: AsyncSession, file_id: int, group_ids: list[uuid.UUID]) -> homework_files.HomeworkFile | None:
    result = await session.execute(
        select(homework_files.HomeworkFile)
        .join(homeworks.Homework, homeworks.Homework.id
              == homework_files.HomeworkFile.homework_id)
        .where(and_(
            homework_files.HomeworkFile.id == file_id,
            homeworks.Homework.group_id.in_(group_ids),
        ))
    )
    return result.scalar_one_or_none()


async def get_materials(session: AsyncSession, homework_id: int) -> tuple[list[homework_files.HomeworkFile], list[homework_links.HomeworkLink]]:
    files = (await session.execute(
        select(homework_files.HomeworkFile).where(
            homework_files.HomeworkFile.homework_id == homework_id)
    )).scalars().all()
    links = (await session.execute(
        select(homework_links.HomeworkLink).where(
            homework_links.HomeworkLink.homework_id == homework_id)
    )).scalars().all()
    return files, links


def _normalize_task_text(text: str) -> str:
    """Приводит формулировку к виду для сопоставления задач при переподготовке."""
    return re.sub(r"\s+", " ", (text or "").lower()).strip(" .,;:!?")


def _solution_keys(task) -> tuple[tuple[str, tuple[str, ...]], str]:
    instruction = _normalize_task_text(task.instruction)
    targets = tuple(sorted(str(t) for t in (task.targets or [])))
    return (instruction, targets), instruction


async def rewrite_homework_tasks(session: AsyncSession, homework_id: int, tasks: list[homework_tasks.HomeworkTask], force: bool = False) -> bool:
    existing = await get_homework_tasks(session, homework_id)
    if existing and not force:
        return False

    # --force удаляет строки, но решения должны пережить переподготовку:
    # иначе каждая правка текста ДЗ стирает уже оплаченные ответы.
    solutions: dict[tuple[str, tuple[str, ...]], str] = {}
    by_instruction: dict[str, list[str]] = defaultdict(list)
    for task in existing:
        if not task.solution:
            continue
        key, instruction = _solution_keys(task)
        solutions[key] = task.solution
        by_instruction[instruction].append(task.solution)

    await session.execute(
        delete(homework_tasks.HomeworkTask).where(
            homework_tasks.HomeworkTask.homework_id == homework_id)
    )
    for task in tasks:
        task.homework_id = homework_id
        key, instruction = _solution_keys(task)
        solution = solutions.get(key)
        if solution is None:
            # Формулировку могли поправить, а задача та же: если такая
            # instruction одна, решение переносим.
            candidates = by_instruction.get(instruction, [])
            if len(candidates) == 1:
                solution = candidates[0]
        if solution:
            task.solution = solution
        session.add(task)
    await session.commit()
    return True


async def get_homework_tasks(session: AsyncSession, homework_id: int) -> list[homework_tasks.HomeworkTask]:
    result = await session.execute(
        select(homework_tasks.HomeworkTask).where(
            homework_tasks.HomeworkTask.homework_id == homework_id
        )
    )
    return result.scalars().all()


async def get_solvable_homework_tasks(session: AsyncSession, homework_id: int) -> list[homework_tasks.HomeworkTask]:
    result = await session.execute(
        select(homework_tasks.HomeworkTask).where(and_(
            homework_tasks.HomeworkTask.homework_id == homework_id,
            homework_tasks.HomeworkTask.status.in_(
                (TaskStatus.READY, TaskStatus.RETELL)),
        ))
    )
    return result.scalars().all()


async def get_homework_task(session: AsyncSession, task_id: int) -> homework_tasks.HomeworkTask | None:
    result = await session.execute(
        select(homework_tasks.HomeworkTask).where(
            homework_tasks.HomeworkTask.id == task_id
        )
    )
    return result.scalar_one_or_none()


async def get_homework_task_for_groups(session: AsyncSession, task_id: int, group_ids: list[uuid.UUID]) -> homework_tasks.HomeworkTask | None:
    result = await session.execute(
        select(homework_tasks.HomeworkTask)
        .join(homeworks.Homework, homeworks.Homework.id
              == homework_tasks.HomeworkTask.homework_id)
        .where(and_(
            homework_tasks.HomeworkTask.id == task_id,
            homeworks.Homework.group_id.in_(group_ids),
        ))
    )
    return result.scalar_one_or_none()


async def save_task_solution(session: AsyncSession, task_id: int, answer: str):
    task = await session.get(homework_tasks.HomeworkTask, task_id)
    if task is None:
        return
    task.solution = answer
    await session.commit()


async def start_solution_revision(session: AsyncSession, task_id: int, user_id: int,
                                  comment: str) -> solution_revisions.SolutionRevision:
    """Заводит попытку правки до вызова ИИ: её считает лимит."""
    revision = solution_revisions.SolutionRevision(
        task_id=task_id, user_id=user_id, comment=comment)
    session.add(revision)
    await session.commit()
    return revision


async def finish_solution_revision(session: AsyncSession, revision_id: int,
                                   answer: str | None) -> None:
    revision = await session.get(
        solution_revisions.SolutionRevision, revision_id)
    if revision is None:
        return
    revision.answer = answer
    await session.commit()


async def count_solution_revisions(session: AsyncSession, user_id: int,
                                   task_id: int, since: datetime) -> int:
    """Сколько правок этой задачи ученик запросил после `since`."""
    result = await session.execute(
        select(func.count())
        .select_from(solution_revisions.SolutionRevision)
        .where(and_(
            solution_revisions.SolutionRevision.user_id == user_id,
            solution_revisions.SolutionRevision.task_id == task_id,
            solution_revisions.SolutionRevision.created_at > since,
        ))
    )
    return result.scalar_one()


async def get_solution_revision(session: AsyncSession, revision_id: int, user_id: int,
                                task_id: int) -> solution_revisions.SolutionRevision | None:
    """Правка конкретного ученика к конкретной задаче. Чужая — None."""
    result = await session.execute(
        select(solution_revisions.SolutionRevision).where(and_(
            solution_revisions.SolutionRevision.id == revision_id,
            solution_revisions.SolutionRevision.user_id == user_id,
            solution_revisions.SolutionRevision.task_id == task_id,
        ))
    )
    return result.scalar_one_or_none()


async def get_solution_revisions(session: AsyncSession, user_id: int, task_id: int,
                                 limit: int = 10) -> list[solution_revisions.SolutionRevision]:
    """Правки этой задачи этого ученика: сначала новые."""
    result = await session.execute(
        select(solution_revisions.SolutionRevision).where(and_(
            solution_revisions.SolutionRevision.user_id == user_id,
            solution_revisions.SolutionRevision.task_id == task_id,
        )).order_by(
            # created_at у пачки правок может совпасть (now() — время операции),
            # поэтому порядок добираем по id.
            solution_revisions.SolutionRevision.created_at.desc(),
            solution_revisions.SolutionRevision.id.desc(),
        ).limit(limit)
    )
    return list(result.scalars().all())


async def main():
    from db.session import SessionLocal
    async with SessionLocal() as session:
        group_ids = list((await session.execute(
            select(study_groups.StudyGroup.id))).scalars())
        res = await get_homework_marks_for_day(
            session, date(2026, 10, 13), group_ids)
        print(res)


if __name__ == "__main__":
    asyncio.run(main())
