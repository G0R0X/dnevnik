from ai.prepare import _resolve_task, analyse
from db.models.homework_tasks import TaskStatus

# Путь нужен только чтобы `_pages_to_pdf` не выбрасывал страницы; файлов
# учебника по нему нет, и функции structure.json это переживают.
BOOK = "test/book"


async def test_unspecified_vocabulary_is_not_a_task():
    for instruction in ("Повторить вокабуляр.", "Выучить слова", "Повторить вокобуляр"):
        task = await _resolve_task(dict(instruction=instruction, status="ready"), BOOK)
        assert task.status == TaskStatus.NOT_SOLVABLE
    task = await _resolve_task(dict(instruction="Повторить слова по теме Food", status="ready"), BOOK)
    assert task.status == TaskStatus.READY


async def test_presentation_retell_requires_pdf():
    item = dict(instruction="Посмотреть презентацию", status="retell")
    assert (await _resolve_task(item, None)).status == TaskStatus.NOT_SOLVABLE
    task = await _resolve_task(item, None, has_files=True, has_pdf=True)
    assert task.status == TaskStatus.RETELL


async def test_english_pages_include_homecoming_and_avoid_internal_numbers():
    for targets, printed, pdf in [(["14"], [138], [135, 136, 137, 138, 139]),
                                  (["26", "27"], [148, 149, 150], [145, 146, 147])]:
        task = await _resolve_task(dict(instruction="Упражнение", status="ready",
                                        textbook_pages=printed, targets=targets), "/english/1")
        assert task.textbook_pages == pdf


async def test_page_without_instruction_is_view_only():
    task = await _resolve_task({
        "instruction": "Стр.126.",
        "status": "needs_clarification",
        "textbook_pages": [126],
        "targets": [],
    }, BOOK)

    assert task.status == TaskStatus.NOT_SOLVABLE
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


async def test_link_is_not_a_source_for_a_solution():
    task = await _resolve_task({
        "instruction": "Открыть ссылку и выписать определения",
        "status": "needs_materials",
        "textbook_pages": [],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None


async def test_page_reference_and_platform_without_conditions():
    for text in ("ФГИС", "выполнить фгис", "Решить https://example.org/task"):
        items = await analyse(text, "Биология", [])
        assert all(item["status"] == "not_solvable" for item in items)
    assert await analyse("https://example.org", "История", []) == []
    item, = await analyse("Стр.126.", "Английский", [])
    task = await _resolve_task(item, "english/1")
    assert task.textbook_pages == [124]
    assert task.status == TaskStatus.NOT_SOLVABLE


async def test_english_exercise_uses_unit_from_other_task():
    task = await _resolve_task({
        "instruction": "Упр.12В", "targets": ["12В"],
        "status": "needs_materials", "needs_textbook": True,
    }, "english/1", shared_unit="Unit Three")
    assert task.status == TaskStatus.READY
    assert task.textbook_pages == [133, 134]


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


async def test_ready_with_page_but_no_textbook_is_not_solvable():
    """У химии нет учебника: «страница 85» — это несуществующая страница."""
    task = await _resolve_task({
        "instruction": "Выполнить задание на стр. 85",
        "status": "ready",
        "textbook_pages": [85],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None


async def test_ready_with_book_reference_but_no_textbook_is_not_solvable():
    task = await _resolve_task({
        "instruction": "Выполнить задание из рабочей тетради",
        "status": "ready",
        "needs_textbook": True,
        "textbook_paragraphs": [],
        "textbook_pages": [],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None


async def test_needs_materials_paragraph_with_file_stays_ready():
    task = await _resolve_task({
        "instruction": "Выполнить задание к §12",
        "status": "needs_materials",
        "textbook_paragraphs": [12],
        "textbook_pages": [],
        "targets": [],
    }, None, has_files=True)

    assert task.status == TaskStatus.READY
    assert task.textbook_pages is None


async def test_needs_materials_paragraph_without_materials_is_not_solvable():
    task = await _resolve_task({
        "instruction": "Выполнить задание к §12",
        "status": "needs_materials",
        "textbook_paragraphs": [12],
        "textbook_pages": [],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None


async def test_ready_with_textbook_but_task_not_found_is_not_solvable():
    """Учебник есть, но номера в нём найти не удалось — решать не по чему."""
    task = await _resolve_task({
        "instruction": "Решить №43.4",
        "status": "ready",
        "needs_textbook": True,
        "textbook_pages": [],
        "targets": ["43.4"],
    }, BOOK)

    assert task.status == TaskStatus.NOT_SOLVABLE
    assert task.textbook_pages is None


async def test_self_contained_ready_with_targets_stays_ready():
    """Условие есть в тексте ДЗ: без учебника задание всё равно решается."""
    task = await _resolve_task({
        "instruction": "Решите уравнение 2x + 3 = 7 (№43.4)",
        "status": "ready",
        "needs_textbook": False,
        "textbook_pages": [],
        "targets": ["43.4"],
    }, BOOK)

    assert task.status == TaskStatus.READY


async def test_ready_without_book_reference_stays_ready():
    """«Повторить типы реакций» решается общими знаниями, учебник не нужен."""
    task = await _resolve_task({
        "instruction": "Повторить типы химических реакций",
        "status": "ready",
        "needs_textbook": False,
        "textbook_paragraphs": [],
        "textbook_pages": [],
        "targets": [],
    }, None)

    assert task.status == TaskStatus.READY
    assert task.textbook_pages is None
