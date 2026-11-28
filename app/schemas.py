from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


OfferCategory = Literal["GPU", "SSD", "Perifericos", "Monitor", "Outro"]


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
    status: str
    created_at: datetime
    posted_at: datetime | None = None


class PendingOffersResponse(BaseModel):
    count: int
    offers: list[OfferResponse]


class MarkPostedResponse(BaseModel):
    message: str
    offer: OfferResponse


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
    """Strict structured JSON output expected from Google Gemini API."""

    is_tech_hardware: bool
    category: OfferCategory = "Outro"
    hype_score: int = Field(ge=1, le=10)
    reason: str = Field(default="", max_length=300)
