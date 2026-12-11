import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.crud.main import get_homeworks_by_kiasuo_ids
from db.models import classes, homework_files, homework_links, homeworks, study_groups, subjects
from db.session import engine
from net.main import sync_homework_materials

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


class FakeContent():
    async def iter_chunked(self, n):
        yield b"content"


class FakeFileResponse():
    def __init__(self):
        self.content = FakeContent()

    def raise_for_status(self):
        return None


class FakeObject():
    async def __aenter__(self):
        return FakeFileResponse()

    async def __aexit__(self, exc_type, exc, tb):
        return None


class FakeHttpSession():
    def get(self, url):
        return FakeObject()


async def make_homework(session):
    suffix = uuid.uuid4().hex[:8]
    class_ = classes.Class(title=f"materials-{suffix}")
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


def make_parsed(links, files):
    """`get_homework_for_week` отдаёт ORM-модель с уже собранными материалами."""
    parsed = homeworks.Homework(
        kiasuo_id=1, subject_id=1, text="task", check_at=date.today(),
        lesson_date=date.today())
    for url, title in links:
        parsed.homework_links.append(
            homework_links.HomeworkLink(url=url, title=title))
    for url, title in files:
        parsed.homework_files.append(
            homework_files.HomeworkFile(url=url, title=title))
    return parsed


async def reload_homework(session, homework):
    """Синк получает ДЗ из `get_homeworks_by_kiasuo_ids` — с загруженными связями."""
    found = await get_homeworks_by_kiasuo_ids(session, [homework.kiasuo_id])
    return found[homework.kiasuo_id]


async def test_materials_added_updated_and_removed(session, tmp_path, monkeypatch):
    monkeypatch.setattr("net.main.HOMEWORK_DIR", tmp_path)
    homework = await make_homework(session)
    keep = homework_files.HomeworkFile(
        homework_id=homework.id, url="/f/a", title="a.txt")
    link = homework_links.HomeworkLink(
        homework_id=homework.id, url="/l/a", title="A")
    session.add_all([keep, link])
    await session.commit()
    homework = await reload_homework(session, homework)

    keep_folder = tmp_path / str(keep.id)
    keep_folder.mkdir()
    (keep_folder / "a.txt").write_bytes(b"old")

    api = make_parsed(
        links=[("/l/a", "A new"), ("/l/b", "B")],
        files=[("/f/a", "a-new.txt"), ("/f/b", "b.txt")])
    await sync_homework_materials(homework, api, session, FakeHttpSession())
    await session.commit()

    links = {link.url: link.title for link in homework.homework_links}
    assert links == {"/l/a": "A new", "/l/b": "B"}
    files = {file.url: file for file in homework.homework_files}
    assert set(files) == {"/f/a", "/f/b"}
    assert files["/f/a"].id == keep.id
    assert files["/f/a"].title == "a-new.txt"
    assert (keep_folder / "a-new.txt").read_bytes() == b"old"
    new_folder = tmp_path / str(files["/f/b"].id)
    assert (new_folder / "b.txt").read_bytes() == b"content"

    api = make_parsed(links=[("/l/b", "B")], files=[("/f/b", "b.txt")])
    await sync_homework_materials(homework, api, session, FakeHttpSession())
    await session.commit()

    assert [link.url for link in homework.homework_links] == ["/l/b"]
    assert [file.url for file in homework.homework_files] == ["/f/b"]
    assert not keep_folder.exists()
    assert files["/f/b"].id == homework.homework_files[0].id


async def test_unchanged_materials_keep_ids(session, tmp_path, monkeypatch):
    monkeypatch.setattr("net.main.HOMEWORK_DIR", tmp_path)
    homework = await reload_homework(session, await make_homework(session))
    api = make_parsed(links=[("/l/a", "A")], files=[("/f/a", "a.txt")])
    await sync_homework_materials(homework, api, session, FakeHttpSession())
    await session.commit()

    file_id = homework.homework_files[0].id
    link_id = homework.homework_links[0].id
    await sync_homework_materials(homework, api, session, FakeHttpSession())
    await session.commit()

    assert [file.id for file in homework.homework_files] == [file_id]
    assert [link.id for link in homework.homework_links] == [link_id]
