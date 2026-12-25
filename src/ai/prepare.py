import json
import logging
import re

from db.models.homework_tasks import HomeworkTask, TaskStatus
from db.crud.main import (
    get_homework,
    get_homework_tasks,
    get_homework_textbook_path,
    get_materials,
    get_subject,
    rewrite_homework_tasks,
)
from db.session import SessionLocal
from ai.client import AIClient, aiclient, search_client
from ai import promts
from ai.page_text import get_pages_text
from ai.utils import extract_json
from file_handling.main import (
    BOOKS_DIR,
    find_pages_by_targets,
    get_page_unit_from_index,
    get_attachment_path,
    get_pages_for_paragraphs,
    get_textbook_pages,
    last_exercise_page,
    normalize_target,
    printed_to_pdf,
)

logger = logging.getLogger(__name__)


def build_analyse_prompt(homework_text: str, subject_name: str, materials: list[dict]) -> list[dict]:
    input_data = {
        "homework_text": homework_text,
        "subject": subject_name,
        "materials": materials,
    }
    return [
        {"role": "system", "content": promts.ANALYSE_HOMEWORK_PROMT},
        {"role": "user", "content": json.dumps(
            input_data, ensure_ascii=False)},
    ]


_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_UNSPECIFIED_WORDS = re.compile(
    r"(?:(?:повторить|выучить|учить|вспомнить)\s+)?(?:вок[ао]буляр|лексик[ау]|слова)[.!]?", re.I)
_PAGES_ONLY = re.compile(r"(?:стр(?:аниц[аы])?|с|p)\.?\s*(\d+(?:\s*[-–—,]\s*\d+)*)\.?", re.I)
_PLATFORM = re.compile(r"(?:(?:выполнить|решить|пройти)\s+)?(?:задани[ея]\s+)?"
                       r"(?:(?:на|в)\s+)?(?:фгис(?:\s+моя школа)?|моя школа)", re.I)
_NO_CONDITION = re.compile(
    r"(?:(?:решить|выполнить|сделать|пройти|открыть|посмотреть|написать)\s*)?"
    r"(?:(?:задани[ея]|дз|тест|конспект)\s*)?(?:(?:по )?ссылк[еау])?", re.I)


async def analyse(homework_text: str, subject_name: str, materials: list[dict]) -> list[dict]:
    """Вызов ИИ №1 — разбиение ДЗ на задачи."""
    homework_text = _URL.sub(" ", homework_text).strip(" \n\r\t.,;:–—-")
    materials = [{"kind": "file", "title": m["title"]} for m in materials if m["kind"] == "file"]
    if not homework_text:
        return []
    if pages := _PAGES_ONLY.fullmatch(homework_text):
        return [dict(instruction=homework_text, status="not_solvable",
                     textbook_pages=pages[1].split(","))]
    if _PLATFORM.fullmatch(homework_text) or (not materials and _NO_CONDITION.fullmatch(homework_text)):
        return [dict(instruction=homework_text, status="not_solvable")]
    prompt = build_analyse_prompt(homework_text, subject_name, materials)
    for attempt in range(1, 4):
        try:
            response = await aiclient.generate(prompt)
            data = extract_json(response)
            return data.get("tasks", [])
        except Exception as error:
            logger.warning("разбор ДЗ (%s): попытка %d/3 не удалась: %s: %s",
                           subject_name, attempt, type(error).__name__, error)
    return []


def _normalize(s: str) -> str:
    """Приводит элемент к сравниваемому виду: строчные, без «№»/«#» и лишних пробелов."""
    return normalize_target(s)


def _clean_target(target: str) -> str:
    """Убирает ведущий «№»/«#»: модель может вернуть «№43.4» вместо «43.4»."""
    text = str(target).strip()
    while text[:1] in ("№", "#"):
        text = text[1:].lstrip()
    return text


def _paragraphs_from_targets(targets: list[str]) -> list[int]:
    """Для задачников с номерами вида «N.M» извлекает номера параграфов N."""
    result: list[int] = []
    for t in targets:
        m = re.match(r"^\s*[№#]?\s*(\d{1,3})\s*\.\s*\d", t)
        if m:
            num = int(m.group(1))
            if num not in result:
                result.append(num)
    return result


def _unit_from_text(*texts: str) -> str | None:
    """Ищет «Unit 2» / «Unit Two» / «юнит 2» в тексте задания.

    В английском учебнике нумерация заданий начинается заново в каждом
    Unit'е, поэтому без номера юнита индекс страниц неоднозначен.
    """
    for text in texts:
        match = re.search(r"\b(?:unit|юнит)\s+([A-Za-zА-Яа-я]+|\d+)", text or "",
                          re.IGNORECASE)
        if match:
            return match.group(0)
    return None


async def find_targets_on_page(client: AIClient, instruction: str, targets: list[str],
                               textbook_path: str, page: int) -> list[str]:
    """Вызов ИИ №2 — по одной странице определяет, какие из targets на ней есть."""
    pdf_path = str(BOOKS_DIR / f"{textbook_path.strip('/')}.pdf")
    images = get_textbook_pages(pdf_path, [page])
    user_data = {
        "instruction": instruction,
        "targets": targets,
    }
    prompt = [
        {"role": "system", "content": promts.FIND_TARGETS_ON_PAGE_PROMT},
        {"role": "user", "content": json.dumps(user_data, ensure_ascii=False)},
    ]
    for attempt in range(1, 4):
        try:
            response = await client.generate_with_images(
                prompt, {f"page_{page}.png": images[page]})
            data = extract_json(response)
            found_raw = data.get("found", [])
            found_norm = {_normalize(x) for x in found_raw}
            return [t for t in targets if _normalize(t) in found_norm]
        except Exception as error:
            logger.warning("стр. %d, номера %s: попытка %d/3 не удалась: %s: %s",
                           page, ", ".join(targets), attempt,
                           type(error).__name__, error)


async def _search_pages(client: AIClient, instruction: str, targets: list[str],
                        textbook_path: str, pages: list[int]) -> tuple[list[int], set[str]]:
    """Проходит страницы с конца, возвращает найденные страницы и совпавшие targets."""
    found_pages: list[int] = []
    found_norm: set[str] = set()
    target_norm = {_normalize(t) for t in targets}

    for page in sorted(pages, reverse=True):
        try:
            page_found = await find_targets_on_page(
                client, instruction, targets, textbook_path, page)
        except Exception:
            page_found = []
        if page_found:
            found_pages.append(page)
            found_norm.update(_normalize(x) for x in page_found)
            if target_norm <= found_norm:
                break
    return found_pages, found_norm


async def search_task_pages(instruction: str, targets: list[str], textbook_path: str,
                            paragraphs: list[int], unit: str | None = None) -> list[int]:
    """Ищет страницы с номерами: сначала готовый индекс, потом ИИ.

    Индекс (`scan.py`) отвечает мгновенно и бесплатно, поэтому им проверяем
    в первую очередь. Если индекса нет или он нашёл не всё — идём по страницам
    параграфа бесплатным GigaChat, при промахе — GLM. Если не помогла
    и вторая модель — возвращаем весь диапазон параграфа.
    """
    total_pages = last_exercise_page(textbook_path) or 0

    index_pages, missing = ([], [str(t) for t in targets])
    if targets:
        index_pages, missing = find_pages_by_targets(
            textbook_path, targets, unit)
        if index_pages and not missing:
            return _add_continuation_pages(index_pages, total_pages)

    paragraph_pages = get_pages_for_paragraphs(textbook_path, paragraphs)
    if targets and total_pages:
        paragraph_pages = [p for p in paragraph_pages if p <= total_pages]
    if not paragraph_pages:
        # индекс нашёл хоть что-то, а сузить больше нечем
        return _add_continuation_pages(index_pages, total_pages) if index_pages else []
    if not targets:
        return paragraph_pages

    found_pages, found_norm = await _search_pages(
        search_client, instruction, targets, textbook_path, paragraph_pages)

    remaining = [t for t in targets if _normalize(t) not in found_norm]
    if remaining and search_client is not aiclient:
        # GigaChat не нашёл всё — перепроверяем те же страницы моделью посильнее
        extra_pages, extra_norm = await _search_pages(
            aiclient, instruction, remaining, textbook_path, paragraph_pages)
        found_pages += extra_pages
        found_norm |= extra_norm

    if all(_normalize(t) in found_norm for t in targets):
        return _add_continuation_pages(found_pages, total_pages)
    return paragraph_pages


def _add_continuation_pages(found_pages: list[int], last_page: int) -> list[int]:
    """Добавляет следующую страницу: задание может обрываться и продолжаться.

    Номер задания печатают только один раз — на странице, где оно начинается,
    поэтому поиск по номерам не увидит продолжение. Берём страницу следом.
    """
    pages = set(found_pages)
    for page in found_pages:
        if page + 1 <= last_page:
            pages.add(page + 1)
    return sorted(pages)


async def prepare_homework(homework_id: int, force: bool = False) -> list[HomeworkTask]:
    """Полный пайплайн подготовки одного домашнего задания.

    Если задачи у ДЗ уже есть — возвращает их и ничего не делает: повторный
    разбор тратил бы ИИ и перезаписывал сохранённые решения. `force=True`
    перечитывает ДЗ заново (нужно, если страницы были определены неверно).

    Если разбор не дал ни одной задачи (ИИ не ответил за три попытки или
    вернул мусор), БД не трогаем и отдаём то, что там уже лежит: иначе
    прогон с `force=True` стёр бы старые задачи, не сохранив новых.
    """
    # Сессию не держим, пока работает ИИ (это минуты): вычитываем всё нужное
    # и закрываем, а на сохранение открываем новую.
    async with SessionLocal() as session:
        homework = await get_homework(session, homework_id)
        if homework is None:
            return []
        existing = await get_homework_tasks(session, homework_id)
        if existing and not force:
            logger.info("ДЗ %d: задачи уже есть, разбор пропущен", homework_id)
            return existing
        subject = await get_subject(session, homework.subject_id)
        files, _ = await get_materials(session, homework_id)

        homework_text = homework.text
        subject_name = subject.name_ru if subject else ""
        # Дальше работаем с простыми значениями: ORM-объекты вне сессии
        # трогать нельзя.
        textbook_path = (await get_homework_textbook_path(session, homework_id)
                         if subject else None)
        has_files = bool(files)
        has_pdf = any((path := get_attachment_path(f.id)) and path.suffix.lower() == ".pdf"
                      for f in files)
        materials = [{"kind": "file", "title": f.title} for f in files]

    if not homework_text.strip():
        logger.info("ДЗ %d: пустой текст, разбирать нечего", homework_id)
        return []

    logger.debug("ДЗ %d (%s): разбор через ИИ, материалов %d, символов %d",
                 homework_id, subject_name, len(materials), len(homework_text))
    tasks_data = await analyse(homework_text, subject_name, materials)
    if tasks_data and has_pdf and re.search(r"(посмотреть|изучить|прочитать)\s+презентацию", homework_text, re.I):
        if not any(_presentation(item.get("instruction") or "") for item in tasks_data):
            tasks_data.insert(0, dict(instruction="Изучить презентацию", status="retell"))

    unit = None
    if textbook_path and len(tasks_data) > 1:
        printed = [p for item in tasks_data
                   for p in _parse_page_numbers(item.get("textbook_pages") or [])]
        if printed:
            unit = get_page_unit_from_index(textbook_path, _pages_to_pdf(printed, textbook_path))

    result_tasks: list[HomeworkTask] = []
    for item in tasks_data:
        result = await _resolve_task(
            item, textbook_path, has_files=has_files, shared_unit=unit, has_pdf=has_pdf)
        if result is not None:
            result_tasks.extend(_split_retell_task(result, textbook_path))

    if not result_tasks:
        # Пустой результат — почти всегда сбой ИИ, а не «в ДЗ нет заданий»:
        # старые задачи не трогаем, иначе force-прогон сотрёт их впустую.
        logger.warning("ДЗ %d: разбор не дал задач, оставляю как было",
                       homework_id)
        return existing

    async with SessionLocal() as session:
        await rewrite_homework_tasks(session, homework_id, result_tasks,
                                     force=force)
    await _warm_retell_text(homework_id, textbook_path, result_tasks)
    logger.info("ДЗ %d (%s): подготовлено задач %d",
                homework_id, subject_name, len(result_tasks))
    return result_tasks


async def _warm_retell_text(homework_id: int, textbook_path: str | None,
                            tasks: list[HomeworkTask]) -> None:
    """Заранее распознаёт страницы пересказа: клик в боте не ждёт OCR.

    Прогрев не спешит, поэтому идёт бесплатным профилем (`OCR_WARMUP_PROVIDER`,
    по умолчанию GigaChat). Результат ложится в кэш, и клик ученика уже
    распознаёт только недостающие страницы быстрой моделью.
    """
    if not textbook_path:
        return
    for task in tasks:
        if task.status != TaskStatus.RETELL or not task.textbook_pages:
            continue
        try:
            await get_pages_text(textbook_path, list(task.textbook_pages),
                                 warmup=True)
        except Exception:
            logger.exception("ДЗ %d: не удалось прогреть текст пересказа",
                             homework_id)


# «§27.28», «§5–6», «§5 и 6» — группа номеров параграфов в тексте задания.
_PARAGRAPH_GROUP = re.compile(
    r"§\s*\d+(?:\s*(?:[.,;:]|[-–—]|и)\s*§?\s*\d+)*")


def _single_paragraph_instruction(instruction: str, paragraph: int) -> str:
    """«Прочитать и изучить §27 и §28» → «Прочитать и изучить §27»."""
    replaced, count = _PARAGRAPH_GROUP.subn(
        f"§{paragraph}", instruction, count=1)
    return replaced if count else f"{instruction} (§{paragraph})"


def _group_instruction(instruction: str, paragraphs: list[int]) -> str:
    """Задание под группу параграфов с общим диапазоном страниц."""
    if len(paragraphs) == 1:
        return _single_paragraph_instruction(instruction, paragraphs[0])
    label = "§" + ", ".join(str(p) for p in paragraphs)
    replaced, count = _PARAGRAPH_GROUP.subn(label, instruction, count=1)
    return replaced if count else f"{instruction} ({label})"


def _split_retell_task(task: HomeworkTask,
                       textbook_path: str | None) -> list[HomeworkTask]:
    """Пересказ нескольких параграфов делит на задачи по параграфу.

    «§27.28» — это два параграфа, и ученик учит их отдельно: у каждой задачи
    свои страницы и свой пересказ. Параграфы, которые в `structure.json`
    начинаются на одной странице (в истории §5–6 — один раздел), остаются
    одной задачей: иначе получились бы две одинаковые.

    Если хотя бы один параграф не находится в `structure.json`, задачу
    не трогаем: задача без страниц хуже общей.
    """
    paragraphs = list(task.textbook_paragraphs or [])
    if task.status != TaskStatus.RETELL or len(paragraphs) < 2:
        return [task]
    if not textbook_path:
        return [task]

    page_sets = [
        get_pages_for_paragraphs(textbook_path, [paragraph],
                                 include_next_page=False)
        for paragraph in paragraphs
    ]
    if not all(page_sets):
        logger.warning("пересказ §%s: не у всех параграфов есть страницы, "
                       "оставляю одной задачей",
                       ", ".join(str(p) for p in paragraphs))
        return [task]

    # Параграфы с одинаковым диапазоном страниц — один раздел учебника.
    groups: list[tuple[list[int], list[int]]] = []
    for paragraph, pages in zip(paragraphs, page_sets):
        if groups and groups[-1][0] == pages:
            groups[-1][1].append(paragraph)
        else:
            groups.append((pages, [paragraph]))

    if len(groups) == 1:
        return [task]

    return [
        HomeworkTask(
            instruction=_group_instruction(task.instruction, group),
            status=TaskStatus.RETELL,
            textbook_paragraphs=group,
            textbook_pages=pages,
            targets=None,
        )
        for pages, group in groups
    ]


def _parse_page_numbers(raw: list) -> list[int]:
    """Достаёт номера страниц даже из «238-239» или «стр. 60»."""
    pages: list[int] = []
    for value in raw:
        interval = re.fullmatch(r"(?:стр\.?\s*)?(\d+)\s*[-–—]\s*(\d+)", str(value).strip(), re.I)
        if interval and 0 < int(interval[2]) - int(interval[1]) <= 30:
            pages.extend(range(int(interval[1]), int(interval[2]) + 1))
            continue
        pages.extend(int(number) for number in re.findall(r"\d+", str(value)))
    return pages


def _pages_to_pdf(pages: list[int], textbook_path: str | None) -> list[int]:
    """Страницы из текста ДЗ — напечатанные номера, а рендер ждёт PDF-страницы."""
    if not pages or not textbook_path:
        return pages
    return [printed_to_pdf(textbook_path, page) for page in pages]


def indexed_task_pages(textbook_path, pages, targets, instruction, paragraphs=(), shared_unit=None):
    unit = _unit_from_text(instruction, *(str(p) for p in paragraphs))
    if not unit and pages:
        unit = get_page_unit_from_index(textbook_path, pages)
    if not unit and not pages:
        unit = shared_unit
    if not targets:
        return pages, [], unit
    found, missing = find_pages_by_targets(textbook_path, targets, unit, anchors=pages)
    last_page = last_exercise_page(textbook_path)
    if last_page and found:
        pages = [p for p in pages if p <= last_page]
    extra = _add_continuation_pages(found, last_page or 0)
    return sorted(set(pages) | set(extra)), missing, unit


def _presentation(instruction):
    return ("платформ" not in instruction.lower()
            and re.match(r"(посмотреть|изучить|прочитать|пересказать)\s+презентацию", instruction, re.I))


async def _resolve_task(item: dict, textbook_path: str | None,
                        has_files: bool = False,
                        shared_unit: str | None = None, has_pdf: bool = False) -> HomeworkTask | None:
    instruction = (item.get("instruction") or "").strip()
    if not instruction:
        return None
    status = (item.get("status") or "").strip().lower()
    if (_PAGES_ONLY.fullmatch(instruction) or _PLATFORM.fullmatch(instruction)
            or (not has_files and _NO_CONDITION.fullmatch(instruction))):
        status = "not_solvable"
    raw_pages = _parse_page_numbers(item.get("textbook_pages") or [])
    # Без учебника печатные номера — страницы несуществующей книги. В БД их
    # не сохраняем: иначе бот предлагает открыть страницу, которой нет.
    pages = _pages_to_pdf(raw_pages, textbook_path) if textbook_path else []
    needs_textbook = bool(item.get("needs_textbook"))
    raw_paragraphs = item.get("textbook_paragraphs") or []
    paragraphs = [int(p) for p in raw_paragraphs if str(p).strip().isdigit()]
    targets = [t for t in (_clean_target(x)
                           for x in (item.get("targets") or [])) if t]
    if not paragraphs and targets:
        paragraphs = _paragraphs_from_targets(targets)

    if not (has_files or pages or paragraphs or targets) and _UNSPECIFIED_WORDS.fullmatch(instruction):
        status = "not_solvable"

    if has_pdf and _presentation(instruction):
        return HomeworkTask(instruction=instruction, status=TaskStatus.RETELL)

    if status == "retell":
        # Для пересказа нужен именно текст параграфа, поэтому берём весь
        # диапазон страниц, но без первой страницы следующего параграфа:
        # она уже относится к другой теме. Страницы из текста ДЗ — только
        # запасной вариант: там часто соседние задания («§5–6, стр. 84 №1»),
        # которые к пересказу не относятся.
        retell_pages: list[int] = []
        if textbook_path and paragraphs:
            retell_pages = get_pages_for_paragraphs(
                textbook_path, paragraphs, include_next_page=False)
        if not retell_pages:
            retell_pages = pages
        if retell_pages:
            logger.debug("ДЗ: пересказ §%s, страниц %d",
                         ", ".join(str(p) for p in paragraphs), len(retell_pages))
            return HomeworkTask(
                instruction=instruction,
                status=TaskStatus.RETELL,
                textbook_paragraphs=paragraphs or None,
                textbook_pages=retell_pages,
                targets=None,
            )
        # Учебника нет или параграф не нашёлся в structure.json — пересказать
        # нечего, честно оставляем задачу нерешаемой.
        return HomeworkTask(
            instruction=instruction,
            status=TaskStatus.NOT_SOLVABLE,
            textbook_paragraphs=paragraphs or None,
            textbook_pages=None,
            targets=None,
        )

    if (status in ("ready", "needs_materials", "needs_clarification")
            and textbook_path):
        pages, missing, unit = indexed_task_pages(
            textbook_path, pages, targets, instruction, raw_paragraphs, shared_unit)
        if paragraphs and (not pages or missing):
            try:
                searched = await search_task_pages(
                    instruction, missing, textbook_path, paragraphs, unit)
            except Exception:
                logger.exception("Не удалось найти страницы параграфов %s", paragraphs)
                searched = []
            pages = sorted(set(pages) | set(searched))

    if status == "ready":
        if (not textbook_path and not has_files
                and (needs_textbook or paragraphs or raw_pages or targets)):
            # Задание ссылается на книгу, которой у группы нет: решать не по
            # чему. Задачи без ссылки на книгу («повторить типы реакций»)
            # остаются ready — их ИИ выполнит общими знаниями.
            return HomeworkTask(
                instruction=instruction,
                status=TaskStatus.NOT_SOLVABLE,
                textbook_paragraphs=paragraphs or None,
                textbook_pages=None,
                targets=targets or None,
            )
        if (textbook_path and not pages and not has_files
                and (needs_textbook or raw_paragraphs)):
            # Учебник есть, но задание в нём найти не удалось: решать не по
            # чему, а пустой вызов ИИ дал бы только пересказ номера.
            return HomeworkTask(
                instruction=instruction,
                status=TaskStatus.NOT_SOLVABLE,
                textbook_paragraphs=paragraphs or None,
                textbook_pages=None,
                targets=targets or None,
            )
        return HomeworkTask(
            instruction=instruction,
            status=TaskStatus.READY,
            textbook_paragraphs=paragraphs or None,
            textbook_pages=pages or None,
            targets=targets or None,
        )

    if status == "not_solvable":
        return HomeworkTask(
            instruction=instruction,
            status=TaskStatus.NOT_SOLVABLE,
            textbook_paragraphs=paragraphs or None,
            textbook_pages=pages or None,
            targets=targets or None,
        )

    if status in ("needs_materials", "needs_clarification"):
        if pages and textbook_path:
            return HomeworkTask(
                instruction=instruction,
                status=TaskStatus.READY,
                textbook_paragraphs=paragraphs or None,
                textbook_pages=sorted(set(pages)) or None,
                targets=targets or None,
            )
        if has_files:
            return HomeworkTask(
                instruction=instruction,
                status=TaskStatus.READY,
                textbook_paragraphs=paragraphs or None,
                textbook_pages=None,
                targets=targets or None,
            )
        # ни учебника, ни файлов — решить не можем
        return HomeworkTask(
            instruction=instruction,
            status=TaskStatus.NOT_SOLVABLE,
            textbook_paragraphs=paragraphs or None,
            textbook_pages=None,
            targets=targets or None,
        )

    # неразобранные статусы — в not_solvable
    return HomeworkTask(
        instruction=instruction,
        status=TaskStatus.NOT_SOLVABLE,
        targets=targets or None,
    )


if __name__ == "__main__":
    import argparse
    import asyncio

    from logging_setup import setup_logging

    parser = argparse.ArgumentParser(description="Разбор одного ДЗ на задачи")
    parser.add_argument("homework_id", type=int, help="id ДЗ в БД")
    parser.add_argument(
        "--force", action="store_true",
        help="перечитать ДЗ даже если задачи уже есть")
    args = parser.parse_args()
    setup_logging()
    asyncio.run(prepare_homework(args.homework_id, force=args.force))
