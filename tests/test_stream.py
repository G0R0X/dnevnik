import asyncio
import json

import pytest
from aiogram import Bot
from aiogram.types import Message

from ai.client import ModelRefusal, RouterAIClient
from tg import main as tg, stream
from tg.stream import preview_text


@pytest.mark.parametrize("partial,expected", [
    ("Готовая часть и сло", "Готовая часть и"),
    ("Ответ **пока не", "Ответ"),
    ("Ответ **уже есть**", "Ответ **уже есть**"),
    (r"Считаем $$\frac{1}{", "Считаем"),
    (r"Считаем $$x^{1/2}$", "Считаем"),
    (r"Считаем $$x^{1/2}$$", r"Считаем $$x^{\frac{1}{2}}$$"),
    ("Итого $x^{1/2}$ и $y", r"Итого $x^{\frac{1}{2}}$ и"),
    ("| A | B |\n|---|---|\n| 1 |", "| A | B |\n|---|---|"),
])
def test_preview(partial, expected):
    assert preview_text(partial) == expected


async def events(finish):
    yield b": keep-alive\n"
    for delta in ({"reasoning": "hidden"}, {"content": "А"}, {"content": "Б"}):
        yield b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode()
    if finish:
        yield b"data: " + json.dumps({"choices": [{"finish_reason": finish}]}).encode()
        yield b'data: {"choices":[],"usage":{"cost":0.02}}\n'
        yield b"data: [DONE]\n"


async def test_stream_only_emits_answer_and_keeps_usage():
    client = RouterAIClient("test")
    parts = []
    assert await client._read_stream(events("stop"), parts.append) == "АБ"
    assert parts == ["А", "Б"]
    assert client.last_usage == {"cost": 0.02}


@pytest.mark.parametrize("finish,error", [
    (None, RuntimeError), ("length", RuntimeError), ("content_filter", ModelRefusal),
])
async def test_incomplete_answer_cannot_be_saved(finish, error):
    with pytest.raises(error):
        await RouterAIClient("test")._read_stream(events(finish), lambda part: None)


@pytest.mark.parametrize("case", ["normal", "leave", "failure", "cached", "repeat"])
async def test_delivery_during_generation(monkeypatch, case):
    calls = []
    sent = asyncio.Event()
    chat = 98765
    monkeypatch.setattr(tg, "_screen_version", {})
    monkeypatch.setattr(tg, "_last_message_id", {})
    monkeypatch.setattr(tg, "_chat_locks", {})
    monkeypatch.setattr(stream, "UPDATE_INTERVAL", 0.01)

    class LocalBot(Bot):
        async def __call__(self, method, **kwargs):
            calls.append(method)
            if not sent.is_set():
                sent.set()
                if case == "failure":
                    raise TimeoutError()
            return message

    async def solve(task_id, on_text, **kwargs):
        if case == "repeat":
            on_text(kwargs["previous_answer"])
            await asyncio.sleep(0.05)
            return kwargs["previous_answer"]
        if case != "cached":
            on_text("Начало решения. " * 8)
            await asyncio.wait_for(sent.wait(), 1)
            if case == "leave":
                tg._bump_screen(chat)
                on_text("Продолжение. " * 8)
                await asyncio.sleep(0.04)
        return "Готовое решение"

    monkeypatch.setattr(tg, "solve_task", solve)
    async with LocalBot("123456:test") as bot:
        message = Message.model_validate({
            "message_id": 1, "date": 1, "chat": {"id": chat, "type": "private"},
            "from": {"id": 123456, "is_bot": True, "first_name": "Test"},
            "text": "Решаю задание…",
        }, context={"bot": bot})
        options = {}
        if case == "repeat":
            options = dict(previous_answer="Старое решение. " * 8, feedback="Проверь", revision=object())
        await tg._run_answer(message, chat, 0, year=2026, week=51, day=1,
                             subject_id=1, task_id=5, revision_id=0, is_retell=False, **options)
    if case == "repeat":
        assert len(calls) == 1
        assert "Уточни" in calls[0].text
        return
    assert len(calls) == (1 if case == "cached" else 2)
    if case != "cached":
        assert calls[0].reply_markup.inline_keyboard[0][0].callback_data == "task:2026:51:1:1:5"
    assert calls[-1].rich_message.markdown.endswith("Готовое решение")
    assert calls[-1].__api_method__ == ("sendRichMessage" if case == "leave" else "editMessageText")
