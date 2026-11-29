from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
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
    settings = Settings(
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_model="gemini-2.5-flash",
    )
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
async def test_gemini_filter_normalizes_home_smart_category_to_casa() -> None:
    fake_response = SimpleNamespace(
        parsed=None,
        text=json.dumps(
            {
                "is_tech_hardware": True,
                "category": "Casa Inteligente",
                "hype_score": 8,
                "reason": "Robô aspirador com ótimo custo-benefício para casa.",
            }
        ),
    )
    fake_client, _ = _build_fake_client(response=fake_response)
    settings = Settings(
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_model="gemini-2.5-flash",
    )
    service = GeminiFilterService(settings, client=fake_client)
    offer = RawOffer(
        title="Robô Aspirador Xiaomi Robot Vacuum S10",
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B0B5X32199",
        price=1299.00,
        old_price=1899.00,
    )

    result = await service.evaluate_offer(offer)

    assert result.is_tech_hardware is True
    assert result.category == "Casa"
    assert result.hype_score == 8
    assert service.is_approved(result) is True


def test_build_garimpo_copy_text_matches_pobre_template() -> None:
    from app.services.gemini_filter import build_garimpo_copy_text

    ev = GeminiFilterResult(
        is_tech_hardware=True,
        category="Outro",
        hype_score=9,
        reason="Smart TV 4K abaixo de 2 mil",
        catchphrase="4K DE 50 POR MENOS DE DOIS MIL",
        clean_title='Smart TV Philips 50" 4K 50PUG7300/78',
        verified_price=1781.0,
        verified_old_price=2499.0,
        verified_coupon="ZOQMELI",
        payment_method="no pix",
        installment_info=None,
    )
    copy_str = build_garimpo_copy_text(
        title="Oferta Smart TV Philips",
        store="Mercado Livre",
        price=1781.0,
        old_price=2499.0,
        coupon="ZOQMELI",
        affiliate_url="https://meli.la/1jcCQqq",
        evaluation=ev,
    )
    expected = (
        "4K DE 50 POR MENOS DE DOIS MIL\n"
        "\n"
        'Smart TV Philips 50" 4K 50PUG7300/78\n'
        "  * loja oficial no Meli\n"
        "  * use o cupom ZOQMELI\n"
        "\n"
        "de 2.499 por 1.781 no pix\n"
        "https://meli.la/1jcCQqq"
    )
    assert copy_str == expected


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
        Settings(llm_provider="gemini", gemini_api_key="test-key", min_hype_score=6),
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
    unconfigured = GeminiFilterService(Settings(llm_provider="gemini", gemini_api_key=""))
    unconfigured_health = await unconfigured.check_health()
    assert unconfigured_health["ok"] is False
    assert unconfigured_health["model_available"] is False

    # 2. Healthy Gemini API
    ok_client, models = _build_fake_client()
    healthy = GeminiFilterService(
        Settings(llm_provider="gemini", gemini_api_key="test-key", gemini_model="gemini-2.5-flash"),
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
        Settings(llm_provider="gemini", gemini_api_key="test-key", gemini_model="gemini-2.5-flash"),
        client=err_client,
    )
    err_health = await failing.check_health()
    assert err_health["ok"] is False
    assert err_health["model_available"] is False


@pytest.mark.asyncio
async def test_ollama_filter_evaluates_offer_and_parses_strict_json() -> None:
    captured_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        ollama_response = {
            "model": "qwen2.5:7b",
            "response": json.dumps(
                {
                    "is_tech_hardware": True,
                    "category": "SSD",
                    "hype_score": 9,
                    "reason": "Excelente SSD NVMe com ótimo preço por GB.",
                }
            ),
            "done": True,
        }
        return httpx.Response(200, json=ollama_response)

    transport = httpx.MockTransport(mock_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        settings = Settings(
            llm_provider="ollama",
            ollama_url="http://100.78.192.97:11434",
            ollama_model="qwen2.5:7b",
            ollama_timeout_seconds=60.0,
        )
        service = GeminiFilterService(settings, http_client=http_client)
        offer = RawOffer(
            title="SSD Kingston NV3 1TB M.2 NVMe",
            store="Amazon",
            original_url="https://www.amazon.com.br/dp/B0DBR3DZVD",
            price=349.90,
            old_price=479.90,
            coupon="TECH50",
        )

        result = await service.evaluate_offer(offer)

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.url == "http://100.78.192.97:11434/api/generate"
    req_body = json.loads(req.content.decode("utf-8"))
    assert req_body["model"] == "qwen2.5:7b"
    assert req_body["stream"] is False
    assert req_body["format"] == "json"
    assert "SSD Kingston NV3" in req_body["prompt"]

    assert result.is_tech_hardware is True
    assert result.category == "SSD"
    assert result.hype_score == 9
    assert "SSD NVMe" in result.reason
    assert service.is_approved(result) is True


@pytest.mark.asyncio
async def test_ollama_filter_fallback_to_gemini_on_timeout() -> None:
    def mock_timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Ollama read timed out after 60s")

    fake_response = SimpleNamespace(
        parsed=GeminiFilterResult(
            is_tech_hardware=True,
            category="Monitor",
            hype_score=8,
            reason="Monitor Gamer 144Hz em preço recorde via fallback Gemini.",
        ),
        text=None,
    )
    fake_client, models = _build_fake_client(response=fake_response)

    transport = httpx.MockTransport(mock_timeout_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        settings = Settings(
            llm_provider="ollama",
            ollama_url="http://100.78.192.97:11434",
            ollama_model="qwen2.5:7b",
            gemini_api_key="valid-gemini-key",
            gemini_model="gemini-2.5-flash",
        )
        service = GeminiFilterService(
            settings,
            client=fake_client,
            http_client=http_client,
        )
        offer = RawOffer(
            title="Monitor Gamer LG UltraGear 24 144Hz",
            store="KaBuM!",
            original_url="https://www.kabum.com.br/produto/12345",
            price=799.00,
        )

        result = await service.evaluate_offer(offer)

    assert len(models.generate_calls) == 1
    assert result.is_tech_hardware is True
    assert result.category == "Monitor"
    assert result.hype_score == 8
    assert "fallback Gemini" in result.reason


@pytest.mark.asyncio
async def test_ollama_filter_raises_error_when_no_gemini_key_for_fallback() -> None:
    def mock_conn_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused by Ollama host")

    transport = httpx.MockTransport(mock_conn_error_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        settings = Settings(
            llm_provider="ollama",
            ollama_url="http://100.78.192.97:11434",
            ollama_model="qwen2.5:7b",
            gemini_api_key="",
        )
        service = GeminiFilterService(settings, http_client=http_client)
        offer = RawOffer(
            title="Headset Redragon Zeus X",
            store="Terabyte",
            original_url="https://www.terabyteshop.com.br/produto/6789",
            price=249.90,
        )

        with pytest.raises(httpx.ConnectError):
            await service.evaluate_offer(offer)


@pytest.mark.asyncio
async def test_ollama_health_check_success_and_fallback() -> None:
    # 1. Ollama reachable and model found
    def mock_tags_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})

    transport_ok = httpx.MockTransport(mock_tags_ok)
    async with httpx.AsyncClient(transport=transport_ok) as http_client:
        settings = Settings(
            llm_provider="ollama",
            ollama_url="http://100.78.192.97:11434",
            ollama_model="qwen2.5:7b",
        )
        service = GeminiFilterService(settings, http_client=http_client)
        health = await service.check_health()
        assert health["ok"] is True
        assert health["provider"] == "ollama"
        assert health["model"] == "qwen2.5:7b"
        assert health["model_available"] is True

    # 2. Ollama down with Gemini fallback ready
    def mock_tags_down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    ok_gemini_client, _ = _build_fake_client()
    transport_down = httpx.MockTransport(mock_tags_down)
    async with httpx.AsyncClient(transport=transport_down) as http_client:
        settings_fallback = Settings(
            llm_provider="ollama",
            ollama_url="http://100.78.192.97:11434",
            ollama_model="qwen2.5:7b",
            gemini_api_key="valid-gemini-key",
            gemini_model="gemini-2.5-flash",
        )
        service_fallback = GeminiFilterService(
            settings_fallback,
            client=ok_gemini_client,
            http_client=http_client,
        )
        health_fallback = await service_fallback.check_health()
        assert health_fallback["ok"] is True
        assert "Gemini fallback is ready" in health_fallback["detail"]

    # 3. Ollama down without Gemini fallback
    async with httpx.AsyncClient(transport=transport_down) as http_client:
        settings_no_fb = Settings(
            llm_provider="ollama",
            ollama_url="http://100.78.192.97:11434",
            ollama_model="qwen2.5:7b",
            gemini_api_key="",
        )
        service_no_fb = GeminiFilterService(settings_no_fb, http_client=http_client)
        health_no_fb = await service_no_fb.check_health()
        assert health_no_fb["ok"] is False
        assert "Cannot reach Ollama" in health_no_fb["detail"]
