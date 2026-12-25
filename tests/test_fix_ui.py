"""Экраны правки ответа: маркер отказа и история. Без БД и сети."""

from datetime import datetime, timezone
from types import SimpleNamespace

import tg.main as tg


def revision(rev_id, comment, answer="текст", moment=None):
    return SimpleNamespace(
        id=rev_id, comment=comment, answer=answer,
        created_at=moment or datetime(2026, 12, 13, 14, 35,
                                      tzinfo=timezone.utc))


def labels(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


def test_feedback_marker_is_recognized():
    assert tg._is_feedback_rejected("FEEDBACK_REJECTED")
    assert tg._is_feedback_rejected(" feedback_rejected \n")
    assert tg._is_feedback_rejected("FEEDBACK_REJECTED\nвторая строка")
    assert not tg._is_feedback_rejected("Ответ исправлен")
    assert not tg._is_feedback_rejected("")


def test_history_lists_revisions_and_marks_current():
    revisions = [revision(3, "Подробнее"), revision(2, "сам придумал"),
                 revision(1, "Короче")]

    text, markup = tg.fix_history_screen(
        2026, 50, 3, 5, 9001, 3, revisions, "базовый ответ")

    assert "Мои правки" in text
    assert text.index("Короче") < text.index("сам придумал") < text.index("Подробнее")
    assert "сейчас" in text
    assert labels(markup)[0] == "Исходный ответ"
    assert labels(markup)[-1] == "<---"


def test_history_has_no_button_for_failed_attempt():
    revisions = [revision(2, "сам придумал", answer=None), revision(1, "Короче")]

    text, markup = tg.fix_history_screen(
        2026, 50, 3, 5, 9001, 1, revisions, "")

    assert "без новой версии" in text
    # Исходного ответа нет, у неудачной попытки кнопки нет: остались «Короче» и выход.
    assert len(labels(markup)) == 2
    assert labels(markup)[-1] == "<---"


def test_history_shows_only_last_revisions():
    revisions = [revision(number, f"правка {number}") for number in
                 range(20, 0, -1)]

    text, markup = tg.fix_history_screen(
        2026, 50, 3, 5, 9001, 20, revisions, "базовый ответ")

    assert "показаны последние 10" in text
    assert "правка 11" in text
    assert "правка 10" not in text
    assert len(labels(markup)) == 1 + 10 + 1  # базовый, десять правок, выход


def test_preset_has_human_name():
    from ai import promts

    assert tg._fix_label(promts.SOLVE_FEEDBACK_PRESETS["short"]) == "Короче"
    assert tg._fix_label("исправь опечатку") == "«исправь опечатку»"


def test_failure_screen_explains_refusal():
    """Отказ — отдельный экран: прежний ответ не выдаётся за исправленный."""
    text, markup = tg.fix_failure_screen(
        2026, 50, 3, 5, 9001, 7, "FEEDBACK_REJECTED", "Старый текст")

    assert text.startswith("ИИ отказался изменить ответ")
    assert "FEEDBACK_REJECTED" not in text
    assert "Старый текст" not in text
    assert "Ответ остался прежним" not in text
    assert labels(markup) == ["Изменить запрос", "<---"]
    # Обе кнопки помнят, чей ответ на экране: cancel возвращает его тем же
    # экраном, menu открывает правку от него же.
    actions = [button.callback_data.rsplit(":", 1)[-1]
               for row in markup.inline_keyboard for button in row]
    assert actions == ["menu", "cancel"]
    revisions = {button.callback_data.split(":")[6]
                 for row in markup.inline_keyboard for button in row}
    assert revisions == {"7"}


def test_reformatted_fraction_is_not_a_new_answer():
    text, markup = tg.fix_failure_screen(
        2026, 50, 3, 5, 9001, 7, r"Ответ  $\frac{1}{2}$", r"Ответ $\dfrac{1}{2}$")
    assert "Уточни" in text
    assert labels(markup) == ["Изменить запрос", "<---"]
