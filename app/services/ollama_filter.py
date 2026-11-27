from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from typing import Any

import httpx

from app.collectors.base import RawOffer
from app.config import Settings
from app.schemas import OfferCategory, OllamaFilterResult

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.DOTALL)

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
    "outro": "Outro",
}

_SYSTEM_PROMPT = """Você é um curador especialista no mercado brasileiro de hardware e tecnologia (PC Gamer, hardware, notebooks e periféricos).
Sua tarefa é avaliar uma oferta e responder ESTRITAMENTE com um único objeto JSON válido, sem texto adicional, sem markdown e sem explicações fora do JSON.

Formato obrigatório do JSON:
{
  "is_tech_hardware": true ou false,
  "category": "GPU" | "SSD" | "Perifericos" | "Monitor" | "Outro",
  "hype_score": inteiro de 1 a 10,
  "reason": "motivo curto em portugues (max 140 caracteres)"
}

Regras de avaliação:
1. is_tech_hardware = true APENAS para: placas de vídeo (GPU), SSDs/NVMe, memórias RAM, processadores, placas-mãe, fontes, gabinetes, coolers, monitores, notebooks, mouses, teclados, headsets, microfones, webcams, cadeiras gamer ou acessórios relevantes de PC/setup.
2. is_tech_hardware = false para: eletrodomésticos, celulares/smartphones comuns, roupas, alimentos, móveis genéricos, livros, brinquedos, cabos genéricos baratos ou itens fora de hardware/tech PC.
3. category deve ser EXATAMENTE uma das 5 opções: "GPU", "SSD", "Perifericos", "Monitor", "Outro" (use "Outro" para notebooks, RAM, CPU, placa-mãe, fonte, gabinete ou itens rejeitados).
4. hype_score (1 a 10): avalie o custo-benefício real no Brasil considerando o preço em Reais (R$) e a relevância do produto.
   - 8 a 10: preço excelente / histórico baixo ou oferta imperdível de hardware desejado.
   - 6 a 7: boa promoção real, vale postar em canal de ofertas de tech.
   - 1 a 5: preço normal/caro, produto genérico sem apelo, ou não é hardware/tech.
"""


def _normalize_category(raw_category: Any) -> OfferCategory:
    if not raw_category:
        return "Outro"
    text = unicodedata.normalize("NFKD", str(raw_category).strip())
    ascii_lower = text.encode("ascii", "ignore").decode("ascii").lower()
    return _VALID_CATEGORIES.get(ascii_lower, "Outro")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse strict JSON from Ollama response, tolerating accidental fences or surrounding text."""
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

    raise ValueError(f"Ollama returned non-JSON payload: {raw_text[:200]!r}")


class OllamaFilterService:
    """Evaluates deal relevance and hype score using a local Ollama LLM instance."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.ollama_concurrency)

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

    async def evaluate_offer(
        self,
        offer: RawOffer,
        client: httpx.AsyncClient,
    ) -> OllamaFilterResult:
        """Send offer details to Ollama /api/generate and validate strict JSON response."""
        payload: dict[str, Any] = {
            "model": self.settings.ollama_model,
            "system": _SYSTEM_PROMPT,
            "prompt": self._build_user_prompt(offer),
            "format": "json",
            "stream": False,
            "options": {
                "temperature": self.settings.ollama_temperature,
                "num_predict": 220,
            },
        }

        async with self._semaphore:
            response = await client.post(
                self.settings.ollama_generate_url,
                json=payload,
                timeout=self.settings.ollama_timeout_seconds,
            )
            response.raise_for_status()

        body = response.json()
        raw_model_output = str(body.get("response") or "").strip()
        if not raw_model_output:
            raise ValueError("Ollama returned an empty 'response' field")

        parsed = _extract_json_object(raw_model_output)

        raw_is_tech = parsed.get("is_tech_hardware", False)
        if isinstance(raw_is_tech, str):
            is_tech = raw_is_tech.strip().lower() in {"true", "1", "yes", "sim"}
        else:
            is_tech = bool(raw_is_tech)

        raw_score = parsed.get("hype_score", 1)
        try:
            score_int = int(round(float(raw_score)))
        except (TypeError, ValueError):
            score_int = 1
        score_int = max(1, min(10, score_int))

        category = _normalize_category(parsed.get("category"))
        reason = str(parsed.get("reason") or "").strip()[:300]

        result = OllamaFilterResult(
            is_tech_hardware=is_tech,
            category=category,
            hype_score=score_int,
            reason=reason,
        )
        logger.info(
            "Ollama evaluated offer",
            extra={
                "title": offer.title[:100],
                "price": offer.price,
                "is_tech_hardware": result.is_tech_hardware,
                "category": result.category,
                "hype_score": result.hype_score,
                "reason": result.reason,
            },
        )
        return result

    def is_approved(self, result: OllamaFilterResult) -> bool:
        """Return True when the offer qualifies to be saved as 'pending'."""
        return result.is_tech_hardware and result.hype_score >= self.settings.min_hype_score

    async def check_health(self, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
        """Verify Ollama HTTP connectivity and whether the configured model is available."""
        should_close = client is None
        active_client = client or httpx.AsyncClient(timeout=5.0)
        try:
            response = await active_client.get(self.settings.ollama_tags_url, timeout=5.0)
            response.raise_for_status()
            data = response.json()
            models = [str(m.get("name", "")) for m in data.get("models", []) if isinstance(m, dict)]
            target = self.settings.ollama_model
            model_available = any(
                m == target or m.startswith(f"{target}-") or m.split(":")[0] == target
                for m in models
            )
            detail = (
                "Ollama reachable and model available"
                if model_available
                else f"Ollama reachable, but model '{target}' is not pulled yet"
            )
            return {
                "ok": True,
                "model": target,
                "model_available": model_available,
                "detail": detail,
            }
        except Exception as exc:
            logger.warning(
                "Ollama health check failed",
                extra={"url": self.settings.ollama_tags_url, "error": str(exc)},
            )
            return {
                "ok": False,
                "model": self.settings.ollama_model,
                "model_available": False,
                "detail": f"Cannot reach Ollama: {exc}",
            }
        finally:
            if should_close:
                await active_client.aclose()
