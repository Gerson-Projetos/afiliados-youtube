from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.collectors.base import RawOffer
from app.config import Settings
from app.schemas import GeminiFilterResult
from app.services.gemini_filter import GeminiFilterService


class _FakeAsyncModels:
    def __init__(
        self,
        *,
        response: Any = None,
        get_error: Exception | None = None,
    ) -> None:
        self._response = response
        self._get_error = get_error
        self.generate_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []

    async def generate_content(
        self,
        *,
        model: str,
        contents: str,
        config: Any,
    ) -> Any:
        self.generate_calls.append({"model": model, "contents": contents, "config": config})
        return self._response

    async def get(self, *, model: str) -> Any:
        self.get_calls.append(model)
        if self._get_error is not None:
            raise self._get_error
        return SimpleNamespace(name=f"models/{model}")


def _build_fake_client(
    *,
    response: Any = None,
    get_error: Exception | None = None,
) -> tuple[Any, _FakeAsyncModels]:
    models = _FakeAsyncModels(response=response, get_error=get_error)
    client = SimpleNamespace(aio=SimpleNamespace(models=models))
    return client, models


@pytest.mark.asyncio
async def test_gemini_filter_parses_strict_json_and_normalizes_category() -> None:
    fake_response = SimpleNamespace(
        parsed=None,
        text=json.dumps(
            {
                "is_tech_hardware": True,
                "category": "Periféricos",
                "hype_score": 8,
                "reason": "Mouse gamer com excelente preço histórico.",
            }
        ),
    )
    fake_client, models = _build_fake_client(response=fake_response)
    settings = Settings(gemini_api_key="test-key", gemini_model="gemini-2.5-flash")
    service = GeminiFilterService(settings, client=fake_client)
    offer = RawOffer(
        title="Mouse Logitech G Pro X Superlight",
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B087LXCTFJ",
        price=499.90,
        old_price=699.90,
    )

    result = await service.evaluate_offer(offer)

    assert len(models.generate_calls) == 1
    call = models.generate_calls[0]
    assert call["model"] == "gemini-2.5-flash"
    assert call["config"].response_mime_type == "application/json"
    assert call["config"].response_schema is GeminiFilterResult

    assert result.is_tech_hardware is True
    assert result.category == "Perifericos"
    assert result.hype_score == 8
    assert service.is_approved(result) is True


@pytest.mark.asyncio
async def test_gemini_filter_supports_parsed_response_and_rejects_low_hype() -> None:
    fake_response = SimpleNamespace(
        parsed=GeminiFilterResult(
            is_tech_hardware=True,
            category="GPU",
            hype_score=5,
            reason="Preço padrão de mercado.",
        ),
        text=None,
    )
    fake_client, _ = _build_fake_client(response=fake_response)
    service = GeminiFilterService(
        Settings(gemini_api_key="test-key", min_hype_score=6),
        client=fake_client,
    )
    offer = RawOffer(
        title="RTX 4060 8GB",
        store="KaBuM!",
        original_url="https://www.kabum.com.br/produto/123",
        price=2299.00,
    )

    result = await service.evaluate_offer(offer)

    assert result.category == "GPU"
    assert result.hype_score == 5
    assert service.is_approved(result) is False


@pytest.mark.asyncio
async def test_gemini_filter_health_checks() -> None:
    # 1. Missing API key
    unconfigured = GeminiFilterService(Settings(gemini_api_key=""))
    unconfigured_health = await unconfigured.check_health()
    assert unconfigured_health["ok"] is False
    assert unconfigured_health["model_available"] is False

    # 2. Healthy Gemini API
    ok_client, models = _build_fake_client()
    healthy = GeminiFilterService(
        Settings(gemini_api_key="test-key", gemini_model="gemini-2.5-flash"),
        client=ok_client,
    )
    ok_health = await healthy.check_health()
    assert ok_health["ok"] is True
    assert ok_health["model"] == "gemini-2.5-flash"
    assert ok_health["model_available"] is True
    assert models.get_calls == ["gemini-2.5-flash"]

    # 3. Failing Gemini API
    err_client, _ = _build_fake_client(get_error=RuntimeError("API quota exceeded"))
    failing = GeminiFilterService(
        Settings(gemini_api_key="test-key", gemini_model="gemini-2.5-flash"),
        client=err_client,
    )
    err_health = await failing.check_health()
    assert err_health["ok"] is False
    assert err_health["model_available"] is False
