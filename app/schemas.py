from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


OfferCategory = Literal["GPU", "SSD", "Perifericos", "Monitor", "Casa", "Outro"]


class OfferResponse(BaseModel):
    """Public offer representation returned to n8n / Telegram workflows."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    external_hash: str
    title: str
    store: str
    original_url: str
    affiliate_url: str
    price: float
    old_price: float | None = None
    coupon: str | None = None
    image_url: str | None = None
    category: str
    hype_score: int
    filter_reason: str | None = None
    copy_text: str | None = None
    status: str
    created_at: datetime
    posted_at: datetime | None = None


class PendingOffersResponse(BaseModel):
    count: int
    offers: list[OfferResponse]


class MarkPostedResponse(BaseModel):
    message: str
    offer: OfferResponse


class ClearOffersResponse(BaseModel):
    message: str
    deleted_count: int


class ScrapeRunResponse(BaseModel):
    status: Literal["accepted", "already_running"]
    run_id: str
    sources_triggered: int
    sources: list[str]
    message: str


class ComponentHealth(BaseModel):
    ok: bool
    detail: str | None = None
    journal_mode: str | None = None
    model: str | None = None
    model_available: bool | None = None


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded", "error"]
    timestamp: datetime
    database: ComponentHealth
    gemini: ComponentHealth


class GeminiFilterResult(BaseModel):
    """Strict structured JSON output expected from LLM filter (Ollama or Gemini)."""

    is_tech_hardware: bool
    category: OfferCategory = "Outro"
    hype_score: int = Field(ge=1, le=10)
    reason: str = Field(default="", max_length=300)
    catchphrase: str = Field(default="", max_length=120)
    clean_title: str = Field(default="", max_length=200)
    verified_price: float | None = Field(default=None)
    verified_old_price: float | None = Field(default=None)
    verified_coupon: str | None = Field(default=None, max_length=100)
    payment_method: str = Field(default="no pix", max_length=40)
    installment_info: str | None = Field(default=None, max_length=120)


LLMFilterResult = GeminiFilterResult


class RawOfferInput(BaseModel):
    """Payload representing a single raw deal ingested from external scrapers/webhooks/n8n."""

    title: str = Field(min_length=3, max_length=500)
    url: str = Field(min_length=5, description="Direct product or deal URL")
    price: float = Field(gt=0, description="Current deal price in BRL")
    old_price: float | None = Field(default=None, gt=0)
    store: str | None = Field(default=None, max_length=120)
    coupon: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None)
    category: str | None = Field(default=None)


class IngestOffersRequest(BaseModel):
    """Batch or webhook request payload to ingest deals directly into pipeline."""

    offers: list[RawOfferInput] = Field(min_length=1, max_length=100)


class IngestOffersResponse(BaseModel):
    message: str
    received: int
    saved_pending: int
    saved_rejected: int
    skipped_duplicates: int
    skipped_disallowed_store: int = 0
    llm_errors: int
    offers: list[OfferResponse]
