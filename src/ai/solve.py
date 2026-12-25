"""Решение домашних заданий с помощью ИИ (этап 4)."""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field, replace

from ai import promts
from ai.client import aiclient
from ai.page_text import get_pages_text
from ai.prepare import indexed_task_pages
from db.crud.main import get_homework, get_homework_task, get_homework_textbook_path, get_materials, get_subject, save_task_solution
from db.models.homework_tasks import TaskStatus
from db.session import SessionLocal
from file_handling.main import (
    BOOKS_DIR,
    exercise_parts,
    load_structure,
    get_attachment_path,
    get_textbook_pages,
    limit_attachment_text,
    normalize_target,
    read_attachment,
)

logger = logging.getLogger(__name__)

# Lock на задачу: параллельные клики по одной кнопке не должны платить дважды.
# Словарь растёт на одну запись на задачу — это дешевле, чем гонки и дубли.
_task_locks: dict[int, asyncio.Lock] = {}


def _model_name() -> str:
    """Модель, которой реально уходит запрос: в логе видно, кто ответил."""
    return getattr(aiclient, "model", "?")


def _usage_note() -> str:
    """Цена последнего вызова ИИ, если провайдер её вернул."""
    usage = getattr(aiclient, "last_usage", None) or {}
    cost = usage.get("cost")
    if not isinstance(cost, (int, float)):
        return ""
    return f", {cost:.3f} ₽"


@dataclass
class SolveContext:
    """Всё, что нужно для решения одной задачи."""

    instruction: str
    targets: list[str]
    subject_name: str
    materials: list[dict]
    status: TaskStatus | None = None
    textbook_path: str | None = None
    textbook_paragraphs: list[int] = field(default_factory=list)
    textbook_pages: list[int] = field(default_factory=list)
    page_images: dict[str, bytes] = field(default_factory=dict)
    attachment_images: dict[str, bytes] = field(default_factory=dict)
    attachment_texts: list[dict] = field(default_factory=list)
    solution: str | None = None
    homework_text: str = ""
    parts: dict[str, list[str]] = field(default_factory=dict)

    @property
    def images(self) -> dict[str, bytes]:
        return {**self.page_images, **self.attachment_images}


def _with_feedback(messages: list[dict], feedback: str | None,
                   previous_answer: str | None) -> list[dict]:
    """Дописывает правку: прошлый ответ модели и замечание к нему.

    Модель видит свой ответ как `assistant`, поэтому правка идёт от того
    ответа, который ученик читает сейчас, а не от общего из БД.
    """
    if not feedback:
        return messages
    return messages + [
        {"role": "assistant", "content": previous_answer or ""},
        {"role": "user", "content": json.dumps({"feedback": feedback},
                                               ensure_ascii=False)},
    ]


def build_solve_prompt(context: SolveContext, targets: list[str],
                       feedback: str | None = None,
                       previous_answer: str | None = None) -> list[dict]:
    """Собирает промпт: каркас + блоки под то, что реально приложено."""
    requirements = promts.SOLVE_REQUIREMENTS + "\n" + promts.ANSWER_FORMAT
    if len(targets) > 1:
        requirements += promts.SOLVE_MULTI_TARGET_REQUIREMENT

    system = promts.SOLVE_TASK_PROMT.format(
        pages_block=promts.SOLVE_PAGES_BLOCK if context.page_images else "",
        attachments_block=(
            promts.SOLVE_ATTACHMENTS_BLOCK
            if context.attachment_images or context.attachment_texts else ""),
        requirements=requirements,
    )
    if feedback:
        system += promts.SOLVE_FEEDBACK_BLOCK
    user_data = {
        "subject": context.subject_name,
        "instruction": context.instruction,
        "targets": targets,
        "materials": context.materials,
    }
    if context.homework_text and context.homework_text != context.instruction:
        user_data["homework_text"] = context.homework_text
    if context.parts:
        user_data["parts"] = {n: context.parts[n] for n in targets if n in context.parts}
    if context.textbook_path and targets:
        structure = load_structure(context.textbook_path) or {}
        checks = {n: values[n] for values in structure.get("answer_pages", {}).values()
                  for n in targets if n in values}
        if checks:
            user_data["textbook_checks"] = checks
    if context.attachment_texts:
        user_data["attachments"] = context.attachment_texts
    return _with_feedback([
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user_data, ensure_ascii=False)},
    ], feedback, previous_answer)


def build_retell_prompt(context: SolveContext, text: str,
                        feedback: str | None = None,
                        previous_answer: str | None = None) -> list[dict]:
    """Промпт пересказа: модель получает текст страниц, а не картинки."""
    user_data = {
        "subject": context.subject_name,
        "instruction": context.instruction,
        "paragraphs": context.textbook_paragraphs,
        "text": text,
    }
    system = promts.RETELL_PARAGRAPH_PROMT + promts.ANSWER_FORMAT
    if feedback:
        system += promts.SOLVE_FEEDBACK_BLOCK
    return _with_feedback([
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(user_data, ensure_ascii=False)},
    ], feedback, previous_answer)


async def load_solve_context(task_id: int) -> SolveContext | None:
    """Собирает контекст решения задачи из БД и файлов."""
    async with SessionLocal() as session:
        task = await get_homework_task(session, task_id)
        if task is None:
            return None
        homework = await get_homework(session, task.homework_id)
        subject = await get_subject(session, homework.subject_id)
        textbook_path = await get_homework_textbook_path(session, homework.id)
        is_retell = task.status == TaskStatus.RETELL

        book_retell = is_retell and bool(task.textbook_pages)
        files, _ = ([], []) if book_retell else await get_materials(
            session, task.homework_id)
        materials = [{"kind": "file", "title": f.title} for f in files]
        attachment_texts, attachment_images = _attachment_content(files)
        pages = list(task.textbook_pages or [])
        if not is_retell and textbook_path and task.targets:
            pages, missing, _ = indexed_task_pages(
                textbook_path, pages, task.targets, task.instruction)
            if missing:
                logger.warning("Задача %d: в индексе не найдено номеров %d из %d",
                               task_id, len(missing), len(task.targets))
        parts = {}
        specific_part = re.search(r"\d+\s*[(.]?\s*[a-dа-г]\b|подпункт|част[ьи]", task.instruction, re.I)
        if textbook_path and task.targets and not specific_part:
            parts = exercise_parts(textbook_path, pages, task.targets)
        page_images = {} if is_retell else _page_images(textbook_path, pages)

        return SolveContext(
            instruction=task.instruction,
            homework_text=re.sub(r"(?:https?://|www\.)\S+", "", homework.text, flags=re.I).strip(),
            parts=parts,
            targets=list(task.targets or []),
            subject_name=subject.name_ru if subject else "",
            materials=materials,
            status=task.status,
            textbook_path=textbook_path,
            textbook_paragraphs=list(task.textbook_paragraphs or []),
            textbook_pages=pages,
            page_images=page_images,
            attachment_images=attachment_images,
            attachment_texts=attachment_texts,
            solution=task.solution,
        )


def _page_images(textbook_path: str | None, pages: list[int]) -> dict[str, bytes]:
    if not textbook_path or not pages:
        return {}
    pdf_path = str(BOOKS_DIR / f"{textbook_path.strip('/')}.pdf")
    return {
        f"page_{page}.png": data
        for page, data in get_textbook_pages(pdf_path, pages).items()
    }


def _attachment_content(files) -> tuple[list[dict], dict[str, bytes]]:
    """Читает вложения: тексты документов и картинки."""
    texts: list[dict] = []
    images: dict[str, bytes] = {}
    for file in files:
        path = get_attachment_path(file.id)
        if path is None:
            continue
        text, file_images = read_attachment(path)
        if text.strip():
            texts.append({
                "title": file.title,
                "text": limit_attachment_text(text),
            })
        images.update(file_images)
    return texts, images


def _clean_answer(text: str) -> str:
    """Страховка: убирает решётки-заголовки, но сохраняет **жирный**."""
    return "\n".join(
        line.lstrip("#").strip() if line.startswith("#") else line
        for line in text.split("\n")
    ).strip()


# Модель иногда выводит план, даже когда промпт его не просит.
_PLAN_HEADER = re.compile(r"^[#*_\s]*план[#*_\s]*:?[#*_\s]*$", re.IGNORECASE)
_RETELL_HEADER = re.compile(r"^[#*_\s]*пересказ[#*_\s]*:?[#*_\s]*$", re.IGNORECASE)
_LIST_ITEM = re.compile(r"^\s*(\d{1,2}[.)]|[-•*–—])\s+")


def _strip_plan(text: str) -> str:
    """Убирает план из начала ответа: он нужен модели, а не ученику.

    Если модель всё же написала «**План**», режем до заголовка «Пересказ»,
    а когда заголовка нет — до конца списка пунктов.
    """
    lines = text.split("\n")
    start = next(
        (index for index, line in enumerate(lines[:6])
         if line.strip() and _PLAN_HEADER.match(line.strip())),
        None,
    )
    if start is None:
        return text

    for index in range(start + 1, len(lines)):
        if _RETELL_HEADER.match(lines[index].strip()):
            rest = "\n".join(lines[index + 1:]).strip()
            # Если после плана ничего нет — лучше отдать как есть, чем пустоту.
            return rest or text

    index = start + 1
    while index < len(lines) and (not lines[index].strip()
                                  or _LIST_ITEM.match(lines[index])):
        index += 1
    rest = "\n".join(lines[index:]).strip()
    return rest or text


async def _solve_retell(task_id: int, context: SolveContext,
                        feedback: str | None = None,
                        previous_answer: str | None = None, on_text=None) -> str:
    """Читает текст параграфа и готовит по нему пересказ."""
    paragraphs = ", ".join(f"§{p}" for p in context.textbook_paragraphs) or "материал"
    started = time.perf_counter()
    images = context.attachment_images
    if context.textbook_path and context.textbook_pages:
        text = await get_pages_text(context.textbook_path, context.textbook_pages)
        if context.textbook_path.strip("/").startswith("physics/") and len(context.textbook_pages) <= 6:
            images = _page_images(context.textbook_path, context.textbook_pages)
    else:
        text = "\n\n".join(item["text"] for item in context.attachment_texts)
    text_seconds = time.perf_counter() - started
    if not text.strip() and not images:
        logger.warning("задача %d: не удалось получить текст параграфа", task_id)
        return ""

    if not feedback:
        logger.info("ИИ: пересказ задачи %d (%s, %s), модель %s: текст %d страниц за %.1f с",
                    task_id, context.subject_name, paragraphs, _model_name(),
                    len(context.textbook_pages), text_seconds)
    started = time.perf_counter()
    prompt = build_retell_prompt(context, text, feedback, previous_answer)
    answer = await _generate_solution(prompt, images, on_text)
    seconds = time.perf_counter() - started
    answer = _strip_plan(answer)
    if answer:
        # Правка — личная: общий пересказ в `solution` не перезаписываем.
        if not feedback:
            async with SessionLocal() as session:
                await save_task_solution(session, task_id, answer)
        if feedback:
            logger.info("ИИ: перерешение задачи %d готово за %.1f с, символов %d%s",
                        task_id, seconds, len(answer), _usage_note())
        else:
            logger.info("ИИ: пересказ задачи %d готов за %.1f с, символов %d%s",
                        task_id, seconds, len(answer), _usage_note())
    return answer


async def solve_task(task_id: int, targets: list[str] | None = None,
                     feedback: str | None = None,
                     previous_answer: str | None = None,
                     revision_id: int | None = None, on_text=None) -> str:
    """Решает задачу по id. targets — решить только часть номеров этой задачи.

    `feedback` — замечание ученика: ответ переделывается от `previous_answer`,
    общий `solution` не читается и не пишется. `revision_id` нужен только
    для лога (был ли ответ базовым или это уже правка правки).

    Один lock на задачу: два ученика могут нажать «Решить с ИИ» одновременно,
    и без него оба увидели бы пустой `solution` и заплатили за один и тот же
    ответ дважды. Второй вызов дождётся первого и прочитает готовое из БД.
    Правку очередь не держит: она общий ответ не трогает, а ждать чужую
    правку той же задачи незачем.
    """
    if feedback:
        return await _solve_task(task_id, targets, feedback, previous_answer,
                                 revision_id, on_text)
    lock = _task_locks.get(task_id)
    if lock is None:
        lock = _task_locks[task_id] = asyncio.Lock()
    async with lock:
        return await _solve_task(task_id, targets, feedback, previous_answer,
                                 revision_id, on_text)


async def _generate_solution(prompt, images, on_text=None):
    if on_text:
        answer = await aiclient.generate_stream(prompt, images, on_text)
    elif images:
        answer = await aiclient.generate_with_images(prompt, images)
    else:
        answer = await aiclient.generate(prompt)
    return _clean_answer(answer)


def _numbered_sections(answer, targets):
    sections = {}
    current = None
    for line in answer.splitlines():
        label = line.strip(" \t*#:.")
        key = normalize_target(label)
        if key in targets and ("№" in label or "**" in line or "." in key):
            if key in sections:
                return {}
            current = key
            sections[current] = [line]
        elif current is not None:
            sections[current].append(line)
    return {key: "\n".join(lines).strip() for key, lines in sections.items()
            if any(line.strip() for line in lines[1:])}


def _part_labels(section):
    return set(re.findall(r"(?m)^[ \t]*\**(?:№?\s*\d+[.)]\s*)?([A-D])(?:\*\*|[.)])", section))


async def _complete_solution(task_id, context, targets, answer):
    answer = await _complete_numbers(task_id, context, targets, answer)
    if not answer or not context.parts:
        return answer
    sections = _numbered_sections(answer, {normalize_target(t) for t in targets})
    for number, parts in context.parts.items():
        if number not in targets:
            continue
        section = answer if len(targets) == 1 else sections.get(normalize_target(number), "")
        present = _part_labels(section)
        missing = [part for part in parts if part not in present]
        if not present or not missing:
            continue
        partial = replace(context, parts={number: missing})
        prompt = build_solve_prompt(partial, [number])
        prompt[0]["content"] += "\nВыполни только пропущенные части " + ", ".join(missing)
        try:
            extra = await _generate_solution(prompt, context.images)
        except Exception:
            logger.exception("Задача %d: не удалось дополнить подпункты", task_id)
            continue
        if _part_labels(extra) == set(missing):
            answer += f"\n\n**№ {number} (продолжение)**\n{extra}"
        else:
            logger.warning("Задача %d: не удалось подтвердить подпункты", task_id)
    return answer


async def _complete_numbers(task_id, context, targets, answer):
    numbers = {normalize_target(t): t for t in targets}
    if len(numbers) < 2 or len(numbers) != len(targets) or not answer:
        return answer
    sections = _numbered_sections(answer, numbers)
    missing = [t for key, t in numbers.items() if key not in sections]
    if not missing or not sections or not answer.startswith(next(iter(sections.values()))):
        return answer

    logger.info("Задача %d: запрашиваю пропущенные номера, %d из %d",
                task_id, len(missing), len(numbers))
    prompt = build_solve_prompt(context, missing)
    prompt[0]["content"] += promts.SOLVE_MISSING_BLOCK
    try:
        extra = await _generate_solution(prompt, context.images)
    except Exception:
        logger.exception("Задача %d: не удалось дополнить решение", task_id)
        return answer
    additions = _numbered_sections(extra, numbers)
    logger.info("Задача %d: дополнение получено%s", task_id, _usage_note())
    if not all(key in sections or key in additions for key in numbers):
        logger.warning("Задача %d: в дополнении остались пропуски", task_id)
        return answer
    return "\n\n".join(sections.get(key) or additions[key] for key in numbers)


async def _solve_task(task_id: int, targets: list[str] | None = None,
                      feedback: str | None = None,
                      previous_answer: str | None = None,
                      revision_id: int | None = None, on_text=None) -> str:
    context = await load_solve_context(task_id)
    if context is None:
        return ""
    if context.status == TaskStatus.NOT_SOLVABLE:
        # Устаревшая кнопка или прямой вызов из CLI: без материалов платный
        # вызов всё равно вернёт отказ, так что ИИ не дёргаем.
        logger.info("задача %d: статус not_solvable, ИИ не вызывается", task_id)
        return ""
    if feedback and not previous_answer:
        logger.warning("задача %d: правка без предыдущего ответа", task_id)
        return ""
    full_solve = targets is None
    if targets is None:
        targets = context.targets
        if context.solution and not feedback:
            logger.info("задача %d: ответ уже есть в БД, ИИ не вызывается", task_id)
            return context.solution

    if feedback:
        source = f"от правки {revision_id}" if revision_id else "от базового ответа"
        logger.info("ИИ: перерешение задачи %d (%s), модель %s, %s, замечание %d символов",
                    task_id, context.subject_name, _model_name(), source,
                    len(feedback))

    if context.status == TaskStatus.RETELL:
        return await _solve_retell(task_id, context, feedback, previous_answer, on_text)

    prompt = build_solve_prompt(context, targets, feedback, previous_answer)
    if not feedback:
        logger.info("ИИ: решение задачи %d (%s), модель %s, номеров %d%s",
                    task_id, context.subject_name, _model_name(), len(targets),
                    ", с картинками" if context.images else "")
    started = time.perf_counter()
    answer = await _generate_solution(prompt, context.images, on_text)
    seconds = time.perf_counter() - started
    logger.info("ИИ: %s задачи %d готово за %.1f с, символов %d%s",
                "перерешение" if feedback else "решение",
                task_id, seconds, len(answer), _usage_note())

    if not feedback:
        answer = await _complete_solution(task_id, context, targets, answer)

    # частичное решение не сохраняем: иначе оно затрёт ответ по всему заданию;
    # правку не сохраняем никогда — она личная и живёт в solution_revisions
    if full_solve and answer and not feedback:
        async with SessionLocal() as session:
            await save_task_solution(session, task_id, answer)
    return answer


if __name__ == "__main__":
    import asyncio

    print(asyncio.run(solve_task(14)))
