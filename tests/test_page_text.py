import ai.page_text as page_text


def test_cache_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(page_text, "BOOKS_DIR", tmp_path)

    page_text._write_cache("/algebra/1", 5, "текст страницы")

    assert page_text._read_cache("/algebra/1", [5]) == {5: "текст страницы"}
    assert page_text._read_cache("/algebra/1", [6]) == {}
    assert (tmp_path / "algebra" / "1" / "ocr" / "5.txt").exists()


class _FakeClient:
    def __init__(self, name: str, used: list[str]):
        self.name = name
        self.used = used

    async def generate_with_images(self, messages, images):
        self.used.append(self.name)
        return "распознанный текст"


class _FakeProfile:
    """Профиль OCR без сети: проверяем, какой из двух выбран."""

    def __init__(self, name: str, used: list[str]):
        self.provider = name
        self.concurrency = 1
        self.is_gigachat = False
        self.start_interval = 0.0
        self.client = _FakeClient(name, used)

    async def wait_cooldown(self) -> None:
        pass

    async def pace_start(self) -> None:
        pass

    async def pause_all(self, seconds: float) -> None:
        pass


def _prepare_scan(tmp_path, monkeypatch, used: list[str]) -> None:
    (tmp_path / "algebra").mkdir()
    (tmp_path / "algebra" / "1.pdf").write_bytes(b"")
    monkeypatch.setattr(page_text, "BOOKS_DIR", tmp_path)
    monkeypatch.setattr(page_text, "FAST_OCR", _FakeProfile("fast", used))
    monkeypatch.setattr(page_text, "WARMUP_OCR", _FakeProfile("slow", used))
    monkeypatch.setattr(page_text, "_page_count", lambda path: 1)
    monkeypatch.setattr(page_text, "_read_text_layers",
                        lambda path, pages: {1: "мало"})
    monkeypatch.setattr(page_text, "_read_cache", lambda path, pages: {})
    monkeypatch.setattr(page_text, "_write_cache", lambda *args: None)
    monkeypatch.setattr(page_text, "get_textbook_pages",
                        lambda path, pages: {1: b"png"})


async def test_warmup_uses_free_profile(tmp_path, monkeypatch):
    used: list[str] = []
    _prepare_scan(tmp_path, monkeypatch, used)

    text = await page_text.get_pages_text("/algebra/1", [1], warmup=True)

    assert text == "распознанный текст"
    assert used == ["slow"]


async def test_click_uses_fast_profile(tmp_path, monkeypatch):
    used: list[str] = []
    _prepare_scan(tmp_path, monkeypatch, used)

    text = await page_text.get_pages_text("/algebra/1", [1])

    assert text == "распознанный текст"
    assert used == ["fast"]
