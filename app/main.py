from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.collectors.registry import build_collectors
from app.config import Settings, get_settings
from app.database import SessionLocal, check_database_health, get_db, init_db
from app.logging_config import configure_logging
from app.models import Offer, OfferStatus, utc_now
from app.schemas import (
    ComponentHealth,
    HealthResponse,
    MarkPostedResponse,
    OfferResponse,
    PendingOffersResponse,
    ScrapeRunResponse,
)
from app.security import verify_api_key
from app.services.affiliate import AffiliateConverter
from app.services.ollama_filter import OllamaFilterService
from app.services.pipeline import DealPipeline

logger = logging.getLogger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    session_factory=SessionLocal,
    ollama_filter: OllamaFilterService | None = None,
    affiliate_converter: AffiliateConverter | None = None,
    init_database: bool = True,
) -> FastAPI:
    """Application factory enabling clean dependency injection in production and tests."""
    active_settings = settings or get_settings()
    configure_logging(
        log_level=active_settings.log_level,
        log_format=active_settings.log_format,
    )

    active_ollama = ollama_filter or OllamaFilterService(active_settings)
    active_affiliate = affiliate_converter or AffiliateConverter(active_settings)
    pipeline = DealPipeline(
        settings=active_settings,
        session_factory=session_factory,
        ollama_filter=active_ollama,
        affiliate_converter=active_affiliate,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        if init_database:
            init_db()
        logger.info(
            "Deals API started",
            extra={
                "app_name": active_settings.app_name,
                "environment": active_settings.environment,
                "ollama_model": active_settings.ollama_model,
            },
        )
        yield
        logger.info("Deals API shutting down")

    application = FastAPI(
        title=active_settings.app_name,
        version=active_settings.app_version,
        description=(
            "Microsserviço de coleta, curadoria via Ollama (qwen2.5:7b) e conversão de "
            "links de afiliados de hardware e tecnologia no Brasil para integração com n8n/Telegram."
        ),
        lifespan=lifespan,
    )

    application.state.settings = active_settings
    application.state.ollama_filter = active_ollama
    application.state.affiliate_converter = active_affiliate
    application.state.pipeline = pipeline

    def _get_settings() -> Settings:
        return active_settings

    application.dependency_overrides[get_settings] = _get_settings

    @application.get(
        "/health",
        response_model=HealthResponse,
        tags=["Observability"],
        summary="Verifica saúde da API, SQLite (WAL) e conexão com Ollama",
    )
    async def health_check(
        request: Request,
        db: Session = Depends(get_db),
    ) -> JSONResponse:
        # 1. Database health
        try:
            db_info = check_database_health(db)
            db_health = ComponentHealth(
                ok=True,
                journal_mode=db_info.get("journal_mode"),
                detail="Database reachable",
            )
        except Exception as exc:
            logger.error("Database health check failed", extra={"error": str(exc)})
            db_health = ComponentHealth(ok=False, detail=str(exc))

        # 2. Ollama health
        ollama_service: OllamaFilterService = request.app.state.ollama_filter
        ollama_info = await ollama_service.check_health()
        ollama_health = ComponentHealth(
            ok=bool(ollama_info.get("ok")),
            model=ollama_info.get("model"),
            model_available=ollama_info.get("model_available"),
            detail=ollama_info.get("detail"),
        )

        if not db_health.ok:
            overall_status = "error"
            http_status = status.HTTP_503_SERVICE_UNAVAILABLE
        elif not ollama_health.ok or not ollama_health.model_available:
            overall_status = "degraded"
            http_status = status.HTTP_200_OK
        else:
            overall_status = "ok"
            http_status = status.HTTP_200_OK

        payload = HealthResponse(
            status=overall_status,
            timestamp=utc_now(),
            database=db_health,
            ollama=ollama_health,
        )
        return JSONResponse(status_code=http_status, content=payload.model_dump(mode="json"))

    @application.post(
        "/scrape/run",
        response_model=ScrapeRunResponse,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(verify_api_key)],
        tags=["Scraper"],
        summary="Dispara coleta de ofertas e filtro via Ollama em background",
    )
    async def trigger_scrape(
        request: Request,
        background_tasks: BackgroundTasks,
        cfg: Settings = Depends(get_settings),
    ) -> ScrapeRunResponse:
        active_pipeline: DealPipeline = request.app.state.pipeline
        run_id = uuid.uuid4().hex[:12]

        if active_pipeline.is_running:
            return ScrapeRunResponse(
                status="already_running",
                run_id=run_id,
                sources_triggered=0,
                sources=[],
                message="Uma execução de coleta e filtro já está em andamento.",
            )

        collectors = build_collectors(cfg)
        source_names = [c.name for c in collectors]

        if collectors:
            background_tasks.add_task(active_pipeline.run, collectors, run_id)

        logger.info(
            "Scrape run accepted",
            extra={"run_id": run_id, "sources_triggered": len(collectors), "sources": source_names},
        )
        return ScrapeRunResponse(
            status="accepted",
            run_id=run_id,
            sources_triggered=len(collectors),
            sources=source_names,
            message=(
                f"Coleta iniciada em background para {len(collectors)} fonte(s)."
                if collectors
                else "Nenhuma fonte habilitada encontrada em sources.json ou RSS_FEEDS."
            ),
        )

    @application.get(
        "/offers/pending",
        response_model=PendingOffersResponse,
        dependencies=[Depends(verify_api_key)],
        tags=["Offers"],
        summary="Lista ofertas aprovadas pendentes ordenadas por hype_score e data",
    )
    def list_pending_offers(
        limit: int = Query(default=5, ge=1, le=100, description="Máximo de ofertas retornadas"),
        db: Session = Depends(get_db),
    ) -> PendingOffersResponse:
        stmt = (
            select(Offer)
            .where(Offer.status == OfferStatus.PENDING.value)
            .order_by(desc(Offer.hype_score), desc(Offer.created_at))
            .limit(limit)
        )
        offers = list(db.execute(stmt).scalars().all())
        return PendingOffersResponse(
            count=len(offers),
            offers=[OfferResponse.model_validate(o) for o in offers],
        )

    @application.post(
        "/offers/{offer_id}/mark-posted",
        response_model=MarkPostedResponse,
        dependencies=[Depends(verify_api_key)],
        tags=["Offers"],
        summary="Marca uma oferta como postada no Telegram e registra posted_at",
    )
    def mark_offer_posted(
        offer_id: int,
        db: Session = Depends(get_db),
    ) -> MarkPostedResponse:
        offer = db.get(Offer, offer_id)
        if offer is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Offer with id={offer_id} not found.",
            )

        if offer.status != OfferStatus.POSTED.value:
            offer.status = OfferStatus.POSTED.value
            offer.posted_at = utc_now()
            db.add(offer)
            db.commit()
            db.refresh(offer)
            logger.info("Offer marked as posted", extra={"offer_id": offer.id, "store": offer.store})
            msg = "Oferta marcada como postada com sucesso."
        else:
            msg = "Oferta já estava marcada como postada."

        return MarkPostedResponse(
            message=msg,
            offer=OfferResponse.model_validate(offer),
        )

    return application


app = create_app()
