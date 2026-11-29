from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from typing import Any

import httpx
from google import genai
from google.genai import types

from app.collectors.base import RawOffer
from app.config import Settings
from app.schemas import GeminiFilterResult, OfferCategory

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.DOTALL)

_PLACEHOLDER_API_KEYS: frozenset[str] = frozenset(
    {
        "",
        "coloque-sua-chave-api-do-gemini-aqui",
        "your-gemini-api-key",
        "changeme",
        "change-me",
    }
)

_VALID_CATEGORIES: dict[str, OfferCategory] = {
    "gpu": "GPU",
    "placa de video": "GPU",
    "placas de video": "GPU",
    "ssd": "SSD",
    "armazenamento": "SSD",
    "nvme": "SSD",
    "perifericos": "Perifericos",
    "periferico": "Perifericos",
    "monitor": "Monitor",
    "monitores": "Monitor",
    "casa": "Casa",
    "casa inteligente": "Casa",
    "casa conectada": "Casa",
    "eletrodomesticos": "Casa",
    "eletroportateis": "Casa",
    "eletro": "Casa",
    "smart home": "Casa",
    "outro": "Outro",
}

_SYSTEM_PROMPT = """Você é um curador especialista no mercado brasileiro de tecnologia (PC Gamer, hardware, notebooks, periféricos, gadgets) e itens interessantes para casa (casa inteligente/conectada, eletroportáteis úteis e eletrodomésticos modernos).
Sua tarefa é avaliar uma oferta e responder ESTRITAMENTE com um único objeto JSON válido, sem texto adicional, sem markdown e sem explicações fora do JSON.

Formato obrigatório do JSON:
{
  "is_tech_hardware": true ou false,
  "category": "GPU" | "SSD" | "Perifericos" | "Monitor" | "Casa" | "Outro",
  "hype_score": inteiro de 1 a 10,
  "reason": "motivo curto em portugues (max 140 caracteres)"
}

Regras de avaliação:
1. is_tech_hardware = true para dois tipos de ofertas:
   a) TECH & HARDWARE: placas de vídeo (GPU), SSDs/NVMe, memórias RAM, processadores, placas-mãe, fontes, gabinetes, coolers, monitores, notebooks, mouses, teclados, headsets, fones bluetooth/TWS, caixas de som, microfones, webcams, smartwatches, tablets, consoles, Smart TVs, roteadores/Starlink, cadeiras gamer ou acessórios relevantes de PC/setup.
   b) ITENS INTERESSANTES PARA CASA: robôs aspiradores, aspiradores verticais/inteligentes, air fryers, cafeteiras expresso/cápsula, dispositivos Alexa/Echo, lâmpadas/tomadas/fechaduras inteligentes, câmeras de segurança Wi-Fi, ar-condicionado inverter, lava-louças, cervejeiras, adegas, projetores, ferramentas elétricas úteis e eletroportáteis modernos de marcas reconhecidas com bom desconto.
2. is_tech_hardware = false para:
   - Listas de compras, guias ("3 melhores...", "5 melhores...", "Seleção especial...", "Veja melhores ofertas", listas de cupons) ou reviews que não sejam a oferta direta de um único produto específico.
   - Ofertas cujo preço atual pareça claramente irreal/incondizente com o produto anunciado (ex: confundido com valor de parcela, valor do desconto/economia, ou produto de R$ 3.000 anunciado por R$ 26).
   - Roupas, calçados, cosméticos, alimentos/mercado, livros comuns, brinquedos infantis, móveis básicos sem diferencial, utensílios domésticos triviais/descartáveis ou cabos genéricos sem marca.
3. category deve ser EXATAMENTE uma das 6 opções: "GPU", "SSD", "Perifericos", "Monitor", "Casa", "Outro" (use "Casa" para itens de casa/eletro/smart home; use "Outro" para notebooks, RAM, CPU, placa-mãe, fonte, gabinete, Smart TVs, gadgets gerais ou itens rejeitados).
4. hype_score (1 a 10): avalie o custo-benefício real no Brasil considerando o preço em Reais (R$) e a relevância do produto.
   - 8 a 10: preço excelente / histórico baixo ou oferta imperdível de tech ou item muito desejado para casa.
   - 6 a 7: boa promoção real de tech ou item interessante para casa, vale postar no canal de ofertas.
   - 1 a 5: preço normal/caro, produto genérico sem apelo, ou fora do escopo de tech e casa.
"""


def _normalize_category(raw_category: Any) -> OfferCategory:
    if not raw_category:
        return "Outro"
    text = unicodedata.normalize("NFKD", str(raw_category).strip())
    ascii_lower = text.encode("ascii", "ignore").decode("ascii").lower()
    return _VALID_CATEGORIES.get(ascii_lower, "Outro")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse strict JSON from Gemini response, tolerating accidental fences or surrounding text."""
    cleaned = _CODE_FENCE_RE.sub("", raw_text.strip()).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        parsed = json.loads(cleaned[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError(f"Gemini returned non-JSON payload: {raw_text[:200]!r}")


def _coerce_result(payload: dict[str, Any]) -> GeminiFilterResult:
    raw_is_tech = payload.get("is_tech_hardware", False)
    if isinstance(raw_is_tech, str):
        is_tech = raw_is_tech.strip().lower() in {"true", "1", "yes", "sim"}
    else:
        is_tech = bool(raw_is_tech)

    raw_score = payload.get("hype_score", 1)
    try:
        score_int = int(round(float(raw_score)))
    except (TypeError, ValueError):
        score_int = 1
    score_int = max(1, min(10, score_int))

    category = _normalize_category(payload.get("category"))
    reason = str(payload.get("reason") or "").strip()[:300]

    return GeminiFilterResult(
        is_tech_hardware=is_tech,
        category=category,
        hype_score=score_int,
        reason=reason,
    )


class GeminiFilterService:
    """Evaluates deal relevance and hype score using Ollama or Google Gemini API."""

    def __init__(
        self,
        settings: Settings,
        client: genai.Client | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.gemini_concurrency)
        self._client: genai.Client | None = client
        self._http_client: httpx.AsyncClient | None = http_client

    def _has_configured_api_key(self) -> bool:
        return self.settings.gemini_api_key.strip().lower() not in _PLACEHOLDER_API_KEYS

    def _get_client(self) -> genai.Client:
        if self._client is not None:
            return self._client

        api_key = self.settings.gemini_api_key.strip()
        if not self._has_configured_api_key():
            raise ValueError("GEMINI_API_KEY is not configured")

        self._client = genai.Client(api_key=api_key)
        return self._client

    def _build_user_prompt(self, offer: RawOffer) -> str:
        lines = [
            f"Título: {offer.title}",
            f"Loja: {offer.store}",
            f"Preço atual: R$ {offer.price:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
        ]
        if offer.old_price and offer.old_price > offer.price:
            discount_pct = ((offer.old_price - offer.price) / offer.old_price) * 100
            old_fmt = f"R$ {offer.old_price:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            lines.append(f"Preço anterior: {old_fmt} (~{discount_pct:.0f}% OFF)")
        if offer.coupon:
            lines.append(f"Cupom: {offer.coupon}")
        lines.append("Responda apenas com o JSON exigido.")
        return "\n".join(lines)

    async def _evaluate_with_ollama(self, offer: RawOffer) -> GeminiFilterResult:
        """Call Ollama /api/generate via async httpx with JSON format enforcement."""
        url = f"{self.settings.ollama_url.rstrip('/')}/api/generate"
        payload = {
            "model": self.settings.ollama_model,
            "system": _SYSTEM_PROMPT,
            "prompt": self._build_user_prompt(offer),
            "stream": False,
            "format": "json",
        }
        timeout = httpx.Timeout(self.settings.ollama_timeout_seconds)

        if self._http_client is not None:
            response = await self._http_client.post(url, json=payload, timeout=timeout)
        else:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, json=payload)

        response.raise_for_status()
        data = response.json()
        raw_output = str(data.get("response") or "").strip()
        if not raw_output:
            raise ValueError(f"Ollama returned an empty response: {data}")

        parsed_dict = _extract_json_object(raw_output)
        return _coerce_result(parsed_dict)

    async def _evaluate_with_gemini(self, offer: RawOffer) -> GeminiFilterResult:
        """Send offer details to Google Gemini API and validate strict JSON response."""
        client = self._get_client()
        config = types.GenerateContentConfig(
            system_instruction=_SYSTEM_PROMPT,
            temperature=self.settings.gemini_temperature,
            response_mime_type="application/json",
            response_schema=GeminiFilterResult,
        )

        async with self._semaphore:
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=self.settings.gemini_model,
                    contents=self._build_user_prompt(offer),
                    config=config,
                ),
                timeout=self.settings.gemini_timeout_seconds,
            )

        parsed_obj = getattr(response, "parsed", None)
        if isinstance(parsed_obj, GeminiFilterResult):
            result = _coerce_result(parsed_obj.model_dump())
        elif isinstance(parsed_obj, dict):
            result = _coerce_result(parsed_obj)
        else:
            raw_model_output = str(getattr(response, "text", None) or "").strip()
            if not raw_model_output:
                raise ValueError("Gemini returned an empty response")
            parsed_dict = _extract_json_object(raw_model_output)
            result = _coerce_result(parsed_dict)

        logger.info(
            "Gemini evaluated offer",
            extra={
                "model": self.settings.gemini_model,
                "title": offer.title[:100],
                "price": offer.price,
                "is_tech_hardware": result.is_tech_hardware,
                "category": result.category,
                "hype_score": result.hype_score,
                "reason": result.reason,
            },
        )
        return result

    async def evaluate_offer(self, offer: RawOffer) -> GeminiFilterResult:
        """Evaluate offer quality using configured LLM provider with automatic Gemini fallback."""
        provider = self.settings.llm_provider.lower()

        if provider == "ollama":
            try:
                result = await self._evaluate_with_ollama(offer)
                logger.info(
                    "Ollama evaluated offer",
                    extra={
                        "model": self.settings.ollama_model,
                        "title": offer.title[:100],
                        "price": offer.price,
                        "is_tech_hardware": result.is_tech_hardware,
                        "category": result.category,
                        "hype_score": result.hype_score,
                        "reason": result.reason,
                    },
                )
                return result
            except (httpx.TimeoutException, httpx.RequestError, httpx.HTTPStatusError) as exc:
                if self._has_configured_api_key():
                    logger.warning(
                        "Ollama evaluation failed due to connection/timeout error; falling back to Gemini",
                        extra={
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                            "ollama_url": self.settings.ollama_url,
                            "ollama_model": self.settings.ollama_model,
                            "gemini_model": self.settings.gemini_model,
                            "title": offer.title[:100],
                        },
                    )
                    return await self._evaluate_with_gemini(offer)

                logger.error(
                    "Ollama evaluation failed and GEMINI_API_KEY is not configured for fallback",
                    extra={
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "ollama_url": self.settings.ollama_url,
                        "title": offer.title[:100],
                    },
                )
                raise
        else:
            return await self._evaluate_with_gemini(offer)

    def is_approved(self, result: GeminiFilterResult) -> bool:
        """Return True when the offer qualifies to be saved as 'pending'."""
        return result.is_tech_hardware and result.hype_score >= self.settings.min_hype_score

    async def _check_gemini_health(self) -> dict[str, Any]:
        """Verify Gemini API key configuration and configured model availability."""
        target = self.settings.gemini_model
        if self._client is None and not self._has_configured_api_key():
            return {
                "ok": False,
                "provider": "gemini",
                "model": target,
                "model_available": False,
                "detail": "GEMINI_API_KEY is not configured",
            }

        try:
            client = self._get_client()
            await asyncio.wait_for(
                client.aio.models.get(model=target),
                timeout=5.0,
            )
            return {
                "ok": True,
                "provider": "gemini",
                "model": target,
                "model_available": True,
                "detail": "Gemini API reachable and model available",
            }
        except Exception as exc:
            logger.warning(
                "Gemini health check failed",
                extra={"model": target, "error": str(exc)},
            )
            return {
                "ok": False,
                "provider": "gemini",
                "model": target,
                "model_available": False,
                "detail": f"Cannot reach Gemini API: {exc}",
            }

    async def check_health(self) -> dict[str, Any]:
        """Verify LLM health according to configured LLM_PROVIDER with fallback status reporting."""
        provider = self.settings.llm_provider.lower()
        if provider == "ollama":
            url = f"{self.settings.ollama_url.rstrip('/')}/api/tags"
            target_model = self.settings.ollama_model
            timeout = httpx.Timeout(5.0)
            try:
                if self._http_client is not None:
                    resp = await self._http_client.get(url, timeout=timeout)
                else:
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        resp = await client.get(url)
                resp.raise_for_status()
                data = resp.json()
                models = [
                    str(m.get("name", ""))
                    for m in data.get("models", [])
                    if isinstance(m, dict)
                ]
                model_found = any(
                    m == target_model or m.startswith(f"{target_model}:")
                    for m in models
                )
                return {
                    "ok": True,
                    "provider": "ollama",
                    "model": target_model,
                    "model_available": model_found or len(models) > 0,
                    "detail": "Ollama API reachable and model available",
                }
            except Exception as exc:
                logger.warning(
                    "Ollama health check failed",
                    extra={"ollama_url": self.settings.ollama_url, "error": str(exc)},
                )
                if self._has_configured_api_key():
                    gemini_health = await self._check_gemini_health()
                    if gemini_health.get("ok"):
                        return {
                            "ok": True,
                            "provider": "ollama",
                            "model": target_model,
                            "model_available": False,
                            "detail": f"Ollama unreachable ({exc}); Gemini fallback is ready",
                        }
                return {
                    "ok": False,
                    "provider": "ollama",
                    "model": target_model,
                    "model_available": False,
                    "detail": f"Cannot reach Ollama at {self.settings.ollama_url}: {exc}",
                }
        else:
            return await self._check_gemini_health()


LLMFilterService = GeminiFilterService
