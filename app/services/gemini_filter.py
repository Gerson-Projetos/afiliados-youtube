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

from app.collectors.base import RawOffer, parse_price_value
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

_SYSTEM_PROMPT = """Você é um curador especialista no mercado brasileiro de tecnologia (PC Gamer, hardware, notebooks, periféricos, gadgets, TVs) e itens interessantes para casa (casa inteligente/conectada, eletroportáteis úteis e eletrodomésticos modernos).
Sua tarefa é avaliar uma oferta, auditar/corrigir os preços reais de ANTES e DEPOIS com base no texto da matéria, e criar a chamada estilo garimpo de ofertas. Responda ESTRITAMENTE com um único objeto JSON válido, sem texto adicional e sem markdown.

Formato obrigatório do JSON:
{
  "is_tech_hardware": true ou false,
  "category": "GPU" | "SSD" | "Perifericos" | "Monitor" | "Casa" | "Outro",
  "hype_score": inteiro de 1 a 10,
  "reason": "motivo curto em portugues (max 140 caracteres)",
  "catchphrase": "FRASE CURTA E CHAMATIVA EM CAIXA ALTA (ex: '4K DE 50 POR MENOS DE DOIS MIL', 'MENOR PREÇO HISTÓRICO NO PIX', 'UPGRADE DE SETUP BARATO')",
  "clean_title": "Nome limpo e objetivo do produto com marca e modelo (ex: 'Smart TV Philips 50\" 4K 50PUG7300/78' ou 'Monitor Gamer AOC AGON G50 24\" 144Hz IPS')",
  "verified_price": numero float com o preço REAL atual da promoção (ou null se não souber),
  "verified_old_price": numero float com o preço REAL anterior/original antes do desconto (ou null se não houver),
  "verified_coupon": "CODIGO DO CUPOM em maiúsculas ou null se não houver",
  "payment_method": "no pix" | "à vista" | "",
  "installment_info": "texto curto de parcelamento se mencionado (ex: 'em até 10x sem juros' ou '182,10 em até 6x sem juros') ou null"
}

Regras de avaliação e auditoria de preço:
1. is_tech_hardware = true para dois tipos de ofertas:
   a) TECH & HARDWARE: placas de vídeo (GPU), SSDs/NVMe, memórias RAM, processadores, placas-mãe, fontes, gabinetes, coolers, monitores, notebooks, mouses, teclados, headsets, fones bluetooth/TWS, caixas de som, microfones, webcams, smartwatches, tablets, consoles, Smart TVs, roteadores/Starlink, cadeiras gamer ou acessórios relevantes de PC/setup.
   b) ITENS INTERESSANTES PARA CASA: robôs aspiradores, aspiradores verticais/inteligentes, air fryers, cafeteiras expresso/cápsula, dispositivos Alexa/Echo, lâmpadas/tomadas/fechaduras inteligentes, câmeras de segurança Wi-Fi, ar-condicionado inverter, lava-louças, cervejeiras, adegas, projetores, ferramentas elétricas úteis e eletroportáteis modernos de marcas reconhecidas com bom desconto.
2. is_tech_hardware = false para:
   - Listas de compras, guias ("3 melhores...", "5 melhores...", "Seleção especial...", "Veja melhores ofertas", listas de cupons) ou reviews que não sejam a oferta direta de um único produto específico.
   - Ofertas cujo preço atual seja irreal/incondizente com o produto anunciado e não possa ser corrigido pelo texto.
   - Roupas, calçados, cosméticos, alimentos/mercado, livros comuns, brinquedos infantis, móveis básicos sem diferencial, utensílios domésticos triviais/descartáveis ou cabos genéricos sem marca.
3. AUDITORIA DE PREÇOS (MUITO IMPORTANTE):
   - Leia o resumo/texto da oferta e confira se "Preço atual" e "Preço anterior" estão corretos.
   - NUNCA confunda o valor do desconto/economia (ex: "economia de R$ 460,89", "desconto direto de R$ 128", "economizando R$ 2.600") nem o valor da parcela (ex: "7x de R$ 53,90") com o preço final do produto!
   - Se o preço extraído estiver errado mas o texto informar o valor verdadeiro do produto, preencha `verified_price` e `verified_old_price` com os valores reais do produto.
   - Se `verified_old_price` for menor ou igual a `verified_price`, ou parecer absurdo (ex: mais de 4x o preço atual sem justificativa), defina `verified_old_price` como null.
4. category deve ser EXATAMENTE uma das 6 opções: "GPU", "SSD", "Perifericos", "Monitor", "Casa", "Outro".
5. hype_score (1 a 10):
   - 8 a 10: preço excelente / histórico baixo ou oferta imperdível.
   - 6 a 7: boa promoção real, vale postar no canal.
   - 1 a 5: preço normal/caro, produto sem apelo, lista de produtos, ou fora do escopo.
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
    catchphrase = str(payload.get("catchphrase") or "").strip().upper()[:120]
    clean_title = str(payload.get("clean_title") or "").strip()[:200]
    verified_price = parse_price_value(payload.get("verified_price"))
    verified_old_price = parse_price_value(payload.get("verified_old_price"))
    if verified_old_price is not None and verified_price is not None and verified_old_price <= verified_price:
        verified_old_price = None

    raw_coupon = payload.get("verified_coupon")
    verified_coupon = (
        str(raw_coupon).strip().upper()[:100]
        if raw_coupon and str(raw_coupon).strip().lower() not in {"null", "none", "nenhum", "-"}
        else None
    )
    payment_method = str(payload.get("payment_method") or "no pix").strip().lower()[:40]
    raw_inst = payload.get("installment_info")
    installment_info = (
        str(raw_inst).strip()[:120]
        if raw_inst and str(raw_inst).strip().lower() not in {"null", "none", "nenhum", "-"}
        else None
    )

    return GeminiFilterResult(
        is_tech_hardware=is_tech,
        category=category,
        hype_score=score_int,
        reason=reason,
        catchphrase=catchphrase,
        clean_title=clean_title,
        verified_price=verified_price,
        verified_old_price=verified_old_price,
        verified_coupon=verified_coupon,
        payment_method=payment_method,
        installment_info=installment_info,
    )


def format_brl_compact(value: float) -> str:
    """Format BRL amount in clean WhatsApp/Telegram garimpo style (e.g. 1781.0 -> '1.781', 145.89 -> '145,89')."""
    if abs(value - round(value)) < 0.005:
        return f"{int(round(value)):,}".replace(",", ".")
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def build_garimpo_copy_text(
    *,
    title: str,
    store: str,
    price: float,
    old_price: float | None,
    coupon: str | None,
    affiliate_url: str,
    evaluation: GeminiFilterResult | None = None,
    payment_method: str = "no pix",
    installments: str | None = None,
) -> str:
    """Build WhatsApp/Telegram deal post in the 'Pobre / Garimpo' visual template."""
    catchphrase = (evaluation.catchphrase.strip().upper() if evaluation and evaluation.catchphrase else "")
    if not catchphrase:
        if old_price and old_price > price:
            pct = int(round(((old_price - price) / old_price) * 100))
            catchphrase = f"DESCONTO DE {pct}% NO PREÇO" if pct >= 10 else "PREÇO BAIXOU AGORA"
        else:
            catchphrase = "OFERTA IMPERDÍVEL AGORA"

    product_name = (
        evaluation.clean_title.strip()
        if evaluation and evaluation.clean_title and len(evaluation.clean_title.strip()) >= 4
        else title.strip()
    )

    store_lower = store.lower()
    if "mercado" in store_lower or "meli" in store_lower:
        store_bullet = "  * loja oficial no Meli"
    elif "amazon" in store_lower:
        store_bullet = "  * vendido na Amazon"
    else:
        store_bullet = f"  * oferta na {store}"

    bullets = [store_bullet]
    if coupon:
        bullets.append(f"  * use o cupom {coupon.strip().upper()}")

    pay_suffix = (
        evaluation.payment_method.strip()
        if evaluation and evaluation.payment_method
        else payment_method.strip()
    )
    pay_str = f" {pay_suffix}" if pay_suffix else ""

    price_fmt = format_brl_compact(price)
    if old_price and old_price > price:
        old_fmt = format_brl_compact(old_price)
        price_line = f"de {old_fmt} por {price_fmt}{pay_str}"
    else:
        price_line = f"por {price_fmt}{pay_str}"

    inst_text = (
        evaluation.installment_info.strip()
        if evaluation and evaluation.installment_info
        else (installments.strip() if installments else "")
    )
    price_block = [price_line]
    if inst_text:
        if not inst_text.lower().startswith("ou "):
            inst_text = f"ou {inst_text}"
        price_block.append(inst_text)

    lines = [
        catchphrase,
        "",
        product_name,
        *bullets,
        "",
        *price_block,
        affiliate_url,
    ]
    return "\n".join(lines)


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
            f"Preço atual extraído: R$ {offer.price:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
        ]
        if offer.old_price and offer.old_price > offer.price:
            discount_pct = ((offer.old_price - offer.price) / offer.old_price) * 100
            old_fmt = f"R$ {offer.old_price:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            lines.append(f"Preço anterior extraído: {old_fmt} (~{discount_pct:.0f}% OFF)")
        if offer.coupon:
            lines.append(f"Cupom extraído: {offer.coupon}")
        if getattr(offer, "installments", None):
            lines.append(f"Parcelamento extraído: {offer.installments}")
        if getattr(offer, "description", ""):
            lines.append(f"Texto/Resumo da oferta: {offer.description[:800]}")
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
