from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collectors.base import BaseCollector, RawOffer
from app.config import Settings
from app.models import Offer, OfferStatus, utc_now
from app.services.affiliate import AffiliateConverter, generate_external_hash
from app.services.ollama_filter import OllamaFilterService

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PipelineStats:
    run_id: str
    sources_attempted: int = 0
    sources_failed: int = 0
    raw_offers_collected: int = 0
    skipped_duplicates: int = 0
    llm_errors: int = 0
    saved_pending: int = 0
    saved_rejected: int = 0
    updated_offers: int = 0


def _ensure_utc(dt: datetime) -> datetime:
    """SQLite often returns naive datetimes; normalize them to UTC-aware."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def should_process_offer(
    existing: Offer | None,
    new_price: float,
    *,
    now: datetime,
    dedup_window_hours: int,
    min_price_drop_percent: float,
) -> bool:
    """Enforce 72h deduplication unless the new price is at least 5% lower."""
    if existing is None:
        return True

    existing_created = _ensure_utc(existing.created_at)
    cutoff = now - timedelta(hours=dedup_window_hours)

    # Older than deduplication window -> allow re-evaluation/refresh
    if existing_created < cutoff:
        return True

    # Within deduplication window -> only allow if price dropped by at least min_price_drop_percent
    if existing.price <= 0:
        return True

    max_allowed_price = existing.price * (1.0 - (min_price_drop_percent / 100.0))
    return new_price <= (max_allowed_price + 1e-6)


class DealPipeline:
    """Orchestrates collecting, deduplicating, affiliate conversion, Ollama filtering, and persistence."""

    def __init__(
        self,
        settings: Settings,
        session_factory: Callable[[], Session],
        ollama_filter: OllamaFilterService,
        affiliate_converter: AffiliateConverter,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.ollama_filter = ollama_filter
        self.affiliate_converter = affiliate_converter
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._lock.locked()

    async def run(self, collectors: list[BaseCollector], run_id: str) -> PipelineStats:
        """Execute full scrape + filter pipeline with per-source error isolation."""
        stats = PipelineStats(run_id=run_id)

        if self._lock.locked():
            logger.warning(
                "Skipping scrape run because another run is already in progress",
                extra={"run_id": run_id},
            )
            return stats

        async with self._lock:
            logger.info(
                "Starting scrape pipeline run",
                extra={"run_id": run_id, "sources_count": len(collectors)},
            )

            scrape_timeout = httpx.Timeout(self.settings.http_timeout_seconds)
            ollama_timeout = httpx.Timeout(self.settings.ollama_timeout_seconds)

            async with (
                httpx.AsyncClient(
                    timeout=scrape_timeout,
                    follow_redirects=True,
                    max_redirects=self.settings.http_max_redirects,
                ) as scrape_client,
                httpx.AsyncClient(timeout=ollama_timeout) as ollama_client,
            ):
                # Phase 1: Collect from every enabled source with fault isolation
                batch_by_hash: dict[str, RawOffer] = {}

                for collector in collectors:
                    stats.sources_attempted += 1
                    try:
                        collected = await collector.collect(scrape_client)
                        stats.raw_offers_collected += len(collected)

                        for raw_offer in collected:
                            ext_hash = generate_external_hash(
                                raw_offer.original_url, raw_offer.title
                            )
                            prev = batch_by_hash.get(ext_hash)
                            # Keep cheapest occurrence if multiple feeds report the same deal
                            if prev is None or raw_offer.price < prev.price:
                                batch_by_hash[ext_hash] = raw_offer
                    except Exception as exc:
                        stats.sources_failed += 1
                        logger.error(
                            "Source collection failed; continuing to next source",
                            extra={
                                "run_id": run_id,
                                "source": collector.name,
                                "url": collector.source.url,
                                "error_type": type(exc).__name__,
                                "error": str(exc),
                            },
                        )

                # Phase 2: Deduplicate, convert affiliate URLs, filter via Ollama, persist
                db = self.session_factory()
                try:
                    for ext_hash, raw_offer in batch_by_hash.items():
                        await self._process_single_offer(
                            db=db,
                            ext_hash=ext_hash,
                            raw_offer=raw_offer,
                            ollama_client=ollama_client,
                            stats=stats,
                        )
                finally:
                    db.close()

            logger.info(
                "Finished scrape pipeline run",
                extra={
                    "run_id": stats.run_id,
                    "sources_attempted": stats.sources_attempted,
                    "sources_failed": stats.sources_failed,
                    "raw_offers_collected": stats.raw_offers_collected,
                    "skipped_duplicates": stats.skipped_duplicates,
                    "llm_errors": stats.llm_errors,
                    "saved_pending": stats.saved_pending,
                    "saved_rejected": stats.saved_rejected,
                    "updated_offers": stats.updated_offers,
                },
            )
            return stats

    async def _process_single_offer(
        self,
        *,
        db: Session,
        ext_hash: str,
        raw_offer: RawOffer,
        ollama_client: httpx.AsyncClient,
        stats: PipelineStats,
    ) -> None:
        now = utc_now()
        existing = db.execute(
            select(Offer).where(Offer.external_hash == ext_hash)
        ).scalar_one_or_none()

        if not should_process_offer(
            existing,
            raw_offer.price,
            now=now,
            dedup_window_hours=self.settings.dedup_window_hours,
            min_price_drop_percent=self.settings.min_price_drop_percent,
        ):
            stats.skipped_duplicates += 1
            logger.debug(
                "Skipping duplicate offer within deduplication window",
                extra={
                    "run_id": stats.run_id,
                    "external_hash": ext_hash[:12],
                    "existing_price": existing.price if existing else None,
                    "new_price": raw_offer.price,
                },
            )
            return

        # Convert affiliate link before saving
        affiliate_url = self.affiliate_converter.convert(raw_offer.original_url)

        # Evaluate deal quality using local Ollama instance
        try:
            evaluation = await self.ollama_filter.evaluate_offer(raw_offer, ollama_client)
        except Exception as exc:
            stats.llm_errors += 1
            logger.error(
                "Ollama filtering failed for offer; skipping persistence",
                extra={
                    "run_id": stats.run_id,
                    "title": raw_offer.title[:120],
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return

        approved = self.ollama_filter.is_approved(evaluation)
        new_status = OfferStatus.PENDING.value if approved else OfferStatus.REJECTED.value

        try:
            if existing is not None:
                # Preserve previous recorded price as old_price if the new feed omitted old_price
                effective_old_price = raw_offer.old_price
                if effective_old_price is None and existing.price > raw_offer.price:
                    effective_old_price = existing.price

                existing.title = raw_offer.title
                existing.store = raw_offer.store
                existing.original_url = raw_offer.original_url
                existing.affiliate_url = affiliate_url
                existing.price = raw_offer.price
                existing.old_price = effective_old_price
                existing.coupon = raw_offer.coupon
                existing.image_url = raw_offer.image_url or existing.image_url
                existing.category = evaluation.category
                existing.hype_score = evaluation.hype_score
                existing.filter_reason = evaluation.reason
                existing.status = new_status
                existing.created_at = now
                existing.posted_at = None
                db.add(existing)
                db.commit()
                stats.updated_offers += 1
            else:
                offer = Offer(
                    external_hash=ext_hash,
                    title=raw_offer.title,
                    store=raw_offer.store,
                    original_url=raw_offer.original_url,
                    affiliate_url=affiliate_url,
                    price=raw_offer.price,
                    old_price=raw_offer.old_price,
                    coupon=raw_offer.coupon,
                    image_url=raw_offer.image_url,
                    category=evaluation.category,
                    hype_score=evaluation.hype_score,
                    filter_reason=evaluation.reason,
                    status=new_status,
                    created_at=now,
                    posted_at=None,
                )
                db.add(offer)
                db.commit()

            if approved:
                stats.saved_pending += 1
            else:
                stats.saved_rejected += 1
        except Exception as exc:
            db.rollback()
            logger.error(
                "Database error while saving offer",
                extra={
                    "run_id": stats.run_id,
                    "external_hash": ext_hash[:12],
                    "error": str(exc),
                },
            )
