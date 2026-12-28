"""Общее для тестов: сайт не ходит за списком моделей на OpenRouter и не меняет config.yaml сам. Тесты автообновления
включают его у себя и подставляют свой список."""
import pytest

from council.web import models_api


@pytest.fixture(autouse=True)
def _no_model_autoupdate(monkeypatch):
    monkeypatch.setattr(models_api, "AUTOSTART", False)
