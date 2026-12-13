import asyncio
from dataclasses import replace

import ai.solve as solve
from ai.solve import SolveContext
from db.models.homework_tasks import TaskStatus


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
