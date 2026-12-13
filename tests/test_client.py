from ai.client import DEFAULT_GIGACHAT_MODEL, build_client


def test_gigachat_does_not_take_routerai_model(monkeypatch):
    """AI_MODEL — имя модели RouterAI: в GigaChat оно даёт 404."""
    monkeypatch.setenv("AI_MODEL", "z-ai/glm-5.3-flash")

    assert build_client("gigachat").model == DEFAULT_GIGACHAT_MODEL


def test_gigachat_uses_explicit_model(monkeypatch):
    monkeypatch.setenv("AI_MODEL", "z-ai/glm-5.3-flash")

    assert build_client("gigachat", "GigaChat-2-Max").model == "GigaChat-2-Max"


def test_routerai_uses_ai_model(monkeypatch):
    monkeypatch.setenv("AI_MODEL", "z-ai/glm-5.3-flash")

    assert build_client("routerai").model == "z-ai/glm-5.3-flash"
