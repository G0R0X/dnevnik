import asyncio
import json
from dataclasses import replace

import ai.solve as solve
from ai import promts
from ai.solve import SolveContext
from db.models.homework_tasks import TaskStatus


def test_only_requested_textbook_answers_are_used():
    context = SolveContext("Вычислить", ["4.32", "4.40"], "Алгебра", [],
                           textbook_path="/algebra/2", homework_text="№4.32, №4.40")
    prompt = solve.build_solve_prompt(context, ["4.32"])
    data = json.loads(prompt[1]["content"])
    assert data["textbook_checks"] == {"4.32": "21"}
    assert data["homework_text"] == "№4.32, №4.40"


async def test_missing_lettered_part(monkeypatch):
    context = SolveContext("Упр.14", ["14"], "Английский", [], parts={"14": ["A", "B"]})
    calls = []

    async def complete(prompt, images):
        assert json.loads(prompt[1]["content"])["parts"] == {"14": ["B"]}
        calls.append(prompt)
        return "**B**\nSecond answer"

    monkeypatch.setattr(solve, "_generate_solution", complete)
    answer = await solve._complete_solution(1, context, ["14"], "**A**\nFirst answer")
    assert "First answer" in answer and "Second answer" in answer
    assert await solve._complete_solution(1, context, ["14"], answer) == answer
    assert len(calls) == 1


async def test_retell_uses_attachment_without_book(monkeypatch):
    context = SolveContext("Изучить презентацию", [], "География", [],
                           attachment_texts=[{"title": "Урок", "text": "Африка"}])

    async def generate(prompt, images, on_text):
        assert json.loads(prompt[1]["content"])["text"] == "Африка"
        return "Пересказ"

    monkeypatch.setattr(solve, "_generate_solution", generate)
    assert await solve._solve_retell(1, context, feedback="Сократи") == "Пересказ"


async def test_physics_retell_includes_original_pages(monkeypatch):
    context = SolveContext("§56", [], "Физика", [], textbook_path="/physics/1",
                           textbook_pages=[215])

    async def read(path, pages):
        return "Формула из OCR"

    async def generate(prompt, images, on_text):
        assert images == {"page_215.png": b"original"}
        return "Пересказ"

    monkeypatch.setattr(solve, "get_pages_text", read)
    monkeypatch.setattr(solve, "_page_images", lambda path, pages: {"page_215.png": b"original"})
    monkeypatch.setattr(solve, "_generate_solution", generate)
    assert await solve._solve_retell(1, context, feedback="Сократи") == "Пересказ"


def test_feedback_block_and_rejection_marker_agree():
    """Маркер отказа в промпте и константа для его обработки не разъезжаются."""
    assert promts.FEEDBACK_REJECTED in promts.SOLVE_FEEDBACK_BLOCK


async def test_solve_task_skips_ai_for_not_solvable(monkeypatch):
    context = SolveContext(
        instruction="Взять книгу в библиотеке",
        targets=[],
        subject_name="Литература",
        materials=[],
        status=TaskStatus.NOT_SOLVABLE,
    )
    called = []

    async def fake_context(task_id):
        return context

    class FakeClient:
        async def generate(self, messages):
            called.append(messages)
            return "ответ"

        async def generate_with_images(self, messages, images):
            called.append(messages)
            return "ответ"

    monkeypatch.setattr(solve, "load_solve_context", fake_context)
    monkeypatch.setattr(solve, "aiclient", FakeClient())

    assert await solve.solve_task(1) == ""
    assert called == []


async def test_partial_answer_is_saved_and_returned_as_is(monkeypatch):
    """«Для пункта а не хватает данных» — это ответ, а не отказ: не режем."""
    context = SolveContext(
        instruction="Решить задание с вариантами а и б",
        targets=[],
        subject_name="Алгебра",
        materials=[],
        status=TaskStatus.READY,
    )
    partial = "а) для пункта а не хватает данных, решаю б: x = 2"
    saved = []

    class FakeClient:
        async def generate(self, messages):
            return partial

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_context(task_id):
        return context

    async def fake_save(session, task_id, answer):
        saved.append(answer)

    monkeypatch.setattr(solve, "load_solve_context", fake_context)
    monkeypatch.setattr(solve, "aiclient", FakeClient())
    monkeypatch.setattr(solve, "SessionLocal", FakeSession)
    monkeypatch.setattr(solve, "save_task_solution", fake_save)

    assert await solve.solve_task(1) == partial
    assert saved == [partial]


async def test_two_clicks_on_same_task_pay_once(monkeypatch):
    """Двое нажали одну задачу: второй ждёт первого и читает ответ из БД."""
    context = SolveContext(
        instruction="Решить №1",
        targets=[],
        subject_name="Алгебра",
        materials=[],
        status=TaskStatus.READY,
    )
    calls = []

    class FakeClient:
        async def generate(self, messages):
            calls.append(messages)
            await asyncio.sleep(0.05)
            return "x = 2"

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_load(task_id):
        return replace(context)

    async def fake_save(session, task_id, answer):
        context.solution = answer

    monkeypatch.setattr(solve, "load_solve_context", fake_load)
    monkeypatch.setattr(solve, "aiclient", FakeClient())
    monkeypatch.setattr(solve, "SessionLocal", FakeSession)
    monkeypatch.setattr(solve, "save_task_solution", fake_save)

    first, second = await asyncio.gather(
        solve.solve_task(9001), solve.solve_task(9001))

    assert first == second == "x = 2"
    assert len(calls) == 1


async def test_feedback_prompt_does_not_save_and_ignores_cache(monkeypatch):
    """Правка идёт от показанного ответа и не трогает общий `solution`."""
    context = SolveContext(
        instruction="Решить №1",
        targets=["1"],
        subject_name="Алгебра",
        materials=[],
        status=TaskStatus.READY,
        solution="старый ответ из кэша",
    )
    calls = []
    saved = []

    class FakeClient:
        async def generate(self, messages):
            calls.append(messages)
            return "новый ответ"

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_context(task_id):
        return context

    async def fake_save(session, task_id, answer):
        saved.append(answer)

    monkeypatch.setattr(solve, "load_solve_context", fake_context)
    monkeypatch.setattr(solve, "aiclient", FakeClient())
    monkeypatch.setattr(solve, "SessionLocal", FakeSession)
    monkeypatch.setattr(solve, "save_task_solution", fake_save)

    answer = await solve.solve_task(
        1, feedback="сделай короче", previous_answer="ответ на экране")

    assert answer == "новый ответ"
    assert saved == []
    messages = calls[0]
    assert messages[2] == {"role": "assistant", "content": "ответ на экране"}
    assert messages[3]["role"] == "user"
    assert "сделай короче" in messages[3]["content"]
    # Промпт правки — это каркас решения плюс блок замечания.
    assert "Режим доработки ответа" in messages[0]["content"]


async def test_rejected_feedback_is_returned_as_marker(monkeypatch):
    """Отказ модели — это не ответ: бот сам превратит маркер в подсказку."""
    context = SolveContext(
        instruction="Решить №1",
        targets=["1"],
        subject_name="Алгебра",
        materials=[],
        status=TaskStatus.READY,
    )
    saved = []

    class FakeClient:
        async def generate(self, messages):
            return "FEEDBACK_REJECTED"

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_context(task_id):
        return context

    async def fake_save(session, task_id, answer):
        saved.append(answer)

    monkeypatch.setattr(solve, "load_solve_context", fake_context)
    monkeypatch.setattr(solve, "aiclient", FakeClient())
    monkeypatch.setattr(solve, "SessionLocal", FakeSession)
    monkeypatch.setattr(solve, "save_task_solution", fake_save)

    answer = await solve.solve_task(
        1, feedback="реши ещё №8", previous_answer="ответ")

    assert answer == "FEEDBACK_REJECTED"
    assert saved == []


async def test_feedback_without_previous_answer_does_not_call_ai(monkeypatch):
    context = SolveContext(
        instruction="Решить №1",
        targets=["1"],
        subject_name="Алгебра",
        materials=[],
        status=TaskStatus.READY,
    )
    called = []

    class FakeClient:
        async def generate(self, messages):
            called.append(messages)
            return "ответ"

    async def fake_context(task_id):
        return context

    monkeypatch.setattr(solve, "load_solve_context", fake_context)
    monkeypatch.setattr(solve, "aiclient", FakeClient())

    assert await solve.solve_task(1, feedback="короче") == ""
    assert called == []
