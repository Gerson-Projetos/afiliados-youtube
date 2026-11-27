from __future__ import annotations

import json

import httpx
import pytest

from app.collectors.base import RawOffer
from app.config import Settings
from app.services.ollama_filter import OllamaFilterService


@pytest.mark.asyncio
async def test_ollama_filter_parses_strict_json_and_normalizes_category() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://ollama:11434/api/generate"
        body = json.loads(request.content)
        assert body["model"] == "qwen2.5:7b"
        assert body["format"] == "json"
        return httpx.Response(
            200,
            json={
                "response": json.dumps(
                    {
                        "is_tech_hardware": True,
                        "category": "Periféricos",
                        "hype_score": 8,
                        "reason": "Mouse gamer com excelente preço histórico.",
                    }
                )
            },
        )

    settings = Settings(ollama_base_url="http://ollama:11434", ollama_model="qwen2.5:7b")
    service = OllamaFilterService(settings)
    offer = RawOffer(
        title="Mouse Logitech G Pro X Superlight",
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B087LXCTFJ",
        price=499.90,
        old_price=699.90,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await service.evaluate_offer(offer, client)

    assert result.is_tech_hardware is True
    assert result.category == "Perifericos"
    assert result.hype_score == 8
    assert service.is_approved(result) is True


@pytest.mark.asyncio
async def test_ollama_filter_rejects_low_hype_or_non_hardware() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "response": json.dumps(
                    {
                        "is_tech_hardware": True,
                        "category": "GPU",
                        "hype_score": 5,
                        "reason": "Preço padrão de mercado.",
                    }
                )
            },
        )

    service = OllamaFilterService(Settings(min_hype_score=6))
    offer = RawOffer(
        title="RTX 4060 8GB",
        store="KaBuM!",
        original_url="https://www.kabum.com.br/produto/123",
        price=2299.00,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await service.evaluate_offer(offer, client)

    assert result.hype_score == 5
    assert service.is_approved(result) is False
