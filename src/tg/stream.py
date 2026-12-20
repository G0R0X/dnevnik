import asyncio
import logging
import re
from contextlib import asynccontextmanager

from tg.formulas import format_formulas

logger = logging.getLogger(__name__)

UPDATE_INTERVAL = 1.2
MIN_PREVIEW = 80
_MARKERS = re.compile(r"(?<!\\)(\$\$?|\*\*)")


def preview_text(text: str) -> str:
    line = text.rsplit("\n", 1)[-1]
    if line.lstrip().startswith("|"):
        text = text[:-len(line)]
    formula = bold = None
    for match in _MARKERS.finditer(text):
        token = match[0]
        if formula:
            if token == formula[0]:
                formula = None
        elif token == "**":
            bold = None if bold else match
        else:
            formula = match
    if bold or formula:
        text = text[:(bold or formula).start()]
    elif text and not text[-1].isspace() and not text.endswith(("$", "$;", "$,", "$:", "**", ".", "!", "?")):
        end = len(text)
        while end and not text[end - 1].isspace():
            end -= 1
        text = text[:end]
    return format_formulas(text.rstrip())


@asynccontextmanager
async def stream_preview(update):
    parts = []
    finished = asyncio.Event()

    async def publish():
        previous = ""
        seen = 0
        while not finished.is_set():
            try:
                await asyncio.wait_for(finished.wait(), UPDATE_INTERVAL)
                return
            except TimeoutError:
                pass
            if len(parts) == seen:
                continue
            seen = len(parts)
            text = preview_text("".join(parts))
            if len(text) < MIN_PREVIEW or text == previous:
                continue
            if not await update(text):
                return
            previous = text

    task = asyncio.create_task(publish())
    try:
        yield parts.append
    finally:
        finished.set()
        try:
            await task
        except Exception as error:
            logger.warning("Предпросмотр ответа остановлен: %s", type(error).__name__)
