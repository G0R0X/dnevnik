from ai.prepare import _resolve_task
from db.models.homework_tasks import TaskStatus


async def test_clarification_with_page_becomes_ready():
    task = await _resolve_task({
        "instruction": "Стр.126.",
        "status": "needs_clarification",
        "textbook_pages": [126],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.READY
    assert task.textbook_pages == [126]
    assert task.targets is None


async def test_clarification_with_file_becomes_ready():
    task = await _resolve_task({
        "instruction": "Прочитать приложенный файл",
        "status": "needs_clarification",
        "textbook_pages": [],
        "targets": [],
    }, None, has_files=True)

    assert task.status == TaskStatus.READY
    assert task.textbook_pages is None


async def test_clarification_without_materials_stays_not_solvable():
    task = await _resolve_task({
        "instruction": "Сделать что-то непонятное",
        "status": "needs_clarification",
        "textbook_pages": [],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None


async def test_not_solvable_stays_not_solvable_even_with_page():
    task = await _resolve_task({
        "instruction": "Взять книгу в библиотеке",
        "status": "not_solvable",
        "textbook_pages": [12],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None
