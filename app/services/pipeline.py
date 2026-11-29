from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collectors.base import BaseCollector, RawOffer, infer_store_from_url
from app.collectors.url_resolver import finalize_allowed_store_url
from app.config import Settings
from app.models import Offer, OfferStatus, utc_now
from app.services.affiliate import (
    AffiliateConverter,
    DisallowedStoreURLError,
    clean_url,
    generate_external_hash,
    is_shortener_url,
)
from app.services.gemini_filter import GeminiFilterService, build_garimpo_copy_text

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PipelineStats:
    run_id: str
    sources_attempted: int = 0
    sources_failed: int = 0
    raw_offers_collected: int = 0
    skipped_duplicates: int = 0
    skipped_disallowed_store: int = 0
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
    """Orchestrates collecting, store whitelist enforcement, deduplicating, affiliate conversion, LLM filtering, and persistence."""

    def __init__(
        self,
        settings: Settings,
        session_factory: Callable[[], Session],
        gemini_filter: GeminiFilterService,
        affiliate_converter: AffiliateConverter,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.gemini_filter = gemini_filter
        self.affiliate_converter = affiliate_converter
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._lock.locked()

    async def _normalize_and_validate_store_url(
        self,
        raw_offer: RawOffer,
        *,
        http_client: httpx.AsyncClient | None,
    ) -> bool:
        """Ensure raw_offer.original_url points to a resolved allowed final store (Amazon BR / Mercado Livre).

        Returns True if valid (mutating raw_offer.original_url/store cleanly), False if disallowed.
        """
        url = raw_offer.original_url.strip()
        if not url:
            return False

        # Expand allowed shortlinks (amzn.to, meli.la, /sec/) when an HTTP client is available
        if self.affiliate_converter.is_allowed_candidate(url) and is_shortener_url(url):
            if http_client is None:
                return False
            resolved = await finalize_allowed_store_url(
                url,
                http_client,
                self.affiliate_converter.allowed_domains,
            )
            if not resolved:
                return False
            raw_offer.original_url = resolved
        elif self.affiliate_converter.is_allowed_final_url(url):
            raw_offer.original_url = clean_url(url)
        else:
            return False

        inferred_store = infer_store_from_url(raw_offer.original_url, fallback="")
        if inferred_store:
            raw_offer.store = inferred_store

        return self.affiliate_converter.is_allowed_final_url(raw_offer.original_url)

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

            async with httpx.AsyncClient(
                timeout=scrape_timeout,
                follow_redirects=True,
                max_redirects=self.settings.http_max_redirects,
            ) as scrape_client:
                # Phase 1: Collect from every enabled source with fault isolation
                batch_by_hash: dict[str, RawOffer] = {}

                for collector in collectors:
                    stats.sources_attempted += 1
                    try:
                        collected = await collector.collect(scrape_client)
                        stats.raw_offers_collected += len(collected)

                        for raw_offer in collected:
                            if not await self._normalize_and_validate_store_url(
                                raw_offer, http_client=scrape_client
                            ):
                                stats.skipped_disallowed_store += 1
                                logger.info(
                                    "Discarding offer outside allowed store domains before LLM",
                                    extra={
                                        "run_id": run_id,
                                        "source": collector.name,
                                        "title": raw_offer.title[:120],
                                        "url": raw_offer.original_url,
                                    },
                                )
                                continue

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

                # Phase 2: Deduplicate, convert affiliate URLs, filter via LLM, persist
                db = self.session_factory()
                try:
                    for ext_hash, raw_offer in batch_by_hash.items():
                        await self._process_single_offer(
                            db=db,
                            ext_hash=ext_hash,
                            raw_offer=raw_offer,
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
                    "skipped_disallowed_store": stats.skipped_disallowed_store,
                    "skipped_duplicates": stats.skipped_duplicates,
                    "llm_errors": stats.llm_errors,
                    "saved_pending": stats.saved_pending,
                    "saved_rejected": stats.saved_rejected,
                    "updated_offers": stats.updated_offers,
                },
            )
            return stats

    async def ingest_offers(
        self,
        raw_offers: list[RawOffer],
        run_id: str = "ingest",
    ) -> tuple[PipelineStats, list[Offer]]:
        """Directly process raw offers (from webhook / n8n) through whitelist, deduplication, AI filter and persistence."""
        stats = PipelineStats(run_id=run_id, raw_offers_collected=len(raw_offers))
        db = self.session_factory()
        saved_offers: list[Offer] = []

        needs_redirect_client = any(
            self.affiliate_converter.is_allowed_candidate(o.original_url)
            and is_shortener_url(o.original_url)
            for o in raw_offers
        )

        http_client: httpx.AsyncClient | None = None
        if needs_redirect_client:
            http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.http_timeout_seconds),
                follow_redirects=True,
                max_redirects=self.settings.http_max_redirects,
            )

        try:
            for raw_offer in raw_offers:
                if not await self._normalize_and_validate_store_url(
                    raw_offer, http_client=http_client
                ):
                    stats.skipped_disallowed_store += 1
                    logger.info(
                        "Discarding ingested offer outside allowed store domains before LLM",
                        extra={
                            "run_id": run_id,
                            "title": raw_offer.title[:120],
                            "url": raw_offer.original_url,
                        },
                    )
                    continue

                ext_hash = generate_external_hash(
                    raw_offer.original_url, raw_offer.title
                )
                offer = await self._process_single_offer(
                    db=db,
                    ext_hash=ext_hash,
                    raw_offer=raw_offer,
                    stats=stats,
                )
                if offer is not None:
                    saved_offers.append(offer)
        finally:
            if http_client is not None:
                await http_client.aclose()
            db.close()
        return stats, saved_offers

    async def _process_single_offer(
        self,
        *,
        db: Session,
        ext_hash: str,
        raw_offer: RawOffer,
        stats: PipelineStats,
    ) -> Offer | None:
        # Hard guard: convert affiliate URL FIRST and discard immediately BEFORE any LLM call
        try:
            affiliate_url = self.affiliate_converter.convert(raw_offer.original_url)
        except DisallowedStoreURLError as exc:
            stats.skipped_disallowed_store += 1
            logger.info(
                "Blocked non-allowed store/blog URL before LLM filtering",
                extra={
                    "run_id": stats.run_id,
                    "title": raw_offer.title[:120],
                    "url": raw_offer.original_url,
                    "error": str(exc),
                },
            )
            return None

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
            return None

        # Evaluate deal quality using configured LLM filter (Ollama with Gemini fallback)
        try:
            evaluation = await self.gemini_filter.evaluate_offer(raw_offer)
        except Exception as exc:
            stats.llm_errors += 1
            logger.error(
                "LLM filtering failed for offer; skipping persistence",
                extra={
                    "run_id": stats.run_id,
                    "title": raw_offer.title[:120],
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return None

        # Apply LLM-audited price/coupon/title corrections when provided
        final_price = (
            evaluation.verified_price
            if evaluation.verified_price and evaluation.verified_price > 0
            else raw_offer.price
        )
        final_old_price = (
            evaluation.verified_old_price
            if evaluation.verified_old_price and evaluation.verified_old_price > final_price
            else raw_offer.old_price
        )
        if final_old_price is not None and final_old_price <= final_price:
            final_old_price = None
        # Guard against unrealistic disparity (e.g. old_price > 4x current price)
        if final_old_price is not None and final_old_price > (final_price * 4.0):
            final_old_price = None

        final_coupon = evaluation.verified_coupon or raw_offer.coupon
        final_title = (
            evaluation.clean_title.strip()
            if evaluation.clean_title and len(evaluation.clean_title.strip()) >= 4
            else raw_offer.title
        )

        approved = self.gemini_filter.is_approved(evaluation)
        new_status = OfferStatus.PENDING.value if approved else OfferStatus.REJECTED.value

        try:
            if existing is not None:
                # Preserve previous recorded price as old_price if the new feed omitted old_price
                effective_old_price = final_old_price
                if effective_old_price is None and existing.price > final_price:
                    effective_old_price = existing.price

                copy_text = build_garimpo_copy_text(
                    title=final_title,
                    store=raw_offer.store,
                    price=final_price,
                    old_price=effective_old_price,
                    coupon=final_coupon,
                    affiliate_url=affiliate_url,
                    evaluation=evaluation,
                    payment_method=getattr(raw_offer, "payment_method", "no pix"),
                    installments=getattr(raw_offer, "installments", None),
                )

                existing.title = final_title
                existing.store = raw_offer.store
                existing.original_url = raw_offer.original_url
                existing.affiliate_url = affiliate_url
                existing.price = final_price
                existing.old_price = effective_old_price
                existing.coupon = final_coupon
                existing.image_url = raw_offer.image_url or existing.image_url
                existing.category = evaluation.category
                existing.hype_score = evaluation.hype_score
                existing.filter_reason = evaluation.reason
                existing.copy_text = copy_text
                existing.status = new_status
                existing.created_at = now
                existing.posted_at = None
                db.add(existing)
                db.commit()
                db.refresh(existing)
                stats.updated_offers += 1
                result_offer = existing
            else:
                copy_text = build_garimpo_copy_text(
                    title=final_title,
                    store=raw_offer.store,
                    price=final_price,
                    old_price=final_old_price,
                    coupon=final_coupon,
                    affiliate_url=affiliate_url,
                    evaluation=evaluation,
                    payment_method=getattr(raw_offer, "payment_method", "no pix"),
                    installments=getattr(raw_offer, "installments", None),
                )

                offer = Offer(
                    external_hash=ext_hash,
                    title=final_title,
                    store=raw_offer.store,
                    original_url=raw_offer.original_url,
                    affiliate_url=affiliate_url,
                    price=final_price,
                    old_price=final_old_price,
                    coupon=final_coupon,
                    image_url=raw_offer.image_url,
                    category=evaluation.category,
                    hype_score=evaluation.hype_score,
                    filter_reason=evaluation.reason,
                    copy_text=copy_text,
                    status=new_status,
                    created_at=now,
                    posted_at=None,
                )
                db.add(offer)
                db.commit()
                db.refresh(offer)
                result_offer = offer

            if approved:
                stats.saved_pending += 1
            else:
                stats.saved_rejected += 1
            return result_offer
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
            return None
