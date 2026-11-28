from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.collectors.base import BaseCollector, RawOffer, SourceConfig
from app.config import Settings
from app.database import create_db_engine, get_db, init_db
from app.main import create_app
from app.models import Offer, OfferStatus, utc_now
from app.schemas import GeminiFilterResult
from app.services.affiliate import AffiliateConverter
from app.services.gemini_filter import GeminiFilterService
from app.services.pipeline import DealPipeline


class StaticCollector(BaseCollector):
    def __init__(self, name: str, offers: list[RawOffer]) -> None:
        super().__init__(SourceConfig(name=name, type="rss", url=f"https://example.com/{name}"))
        self._offers = offers

    async def collect(self, client: httpx.AsyncClient) -> list[RawOffer]:
        return list(self._offers)


class FailingCollector(BaseCollector):
    def __init__(self, name: str) -> None:
        super().__init__(SourceConfig(name=name, type="rss", url=f"https://broken.example.com/{name}"))

    async def collect(self, client: httpx.AsyncClient) -> list[RawOffer]:
        raise httpx.ReadTimeout("Simulated timeout")


class FakeGeminiFilter(GeminiFilterService):
    def __init__(self, settings: Settings, mapping: dict[str, GeminiFilterResult]) -> None:
        super().__init__(settings)
        self.mapping = mapping
        self.calls: list[str] = []

    async def evaluate_offer(self, offer: RawOffer) -> GeminiFilterResult:
        self.calls.append(offer.title)
        return self.mapping[offer.title]

    async def check_health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "model": self.settings.gemini_model,
            "model_available": True,
            "detail": "Mock Gemini API healthy",
        }


@pytest.mark.asyncio
async def test_pipeline_fault_isolation_and_72h_price_drop_rule(tmp_path: Path) -> None:
    db_file = tmp_path / "test_deals.db"
    settings = Settings(
        api_key="secret-key",
        database_url=f"sqlite:///{db_file.as_posix()}",
        amazon_affiliate_tag="meutag-20",
        dedup_window_hours=72,
        min_price_drop_percent=5.0,
        min_hype_score=6,
    )
    engine = create_db_engine(settings.database_url)
    init_db(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    good_offer = RawOffer(
        title="SSD NVMe 1TB WD Black SN770",
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B09QV692XY?utm_source=abc&tag=old-20",
        price=400.00,
        old_price=520.00,
    )
    bad_offer = RawOffer(
        title="Camiseta Básica Algodão",
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B000000001",
        price=49.90,
    )
    disallowed_blog_offer = RawOffer(
        title="Oferta Notebook no Blog Canaltech",
        store="Canaltech",
        original_url="https://canaltech.com.br/ofertas/notebook-barato-123/",
        price=2499.90,
    )
    disallowed_kabum_offer = RawOffer(
        title="RTX 4060 na KaBuM!",
        store="KaBuM!",
        original_url="https://www.kabum.com.br/produto/999999",
        price=1799.90,
    )

    fake_gemini = FakeGeminiFilter(
        settings,
        {
            good_offer.title: GeminiFilterResult(
                is_tech_hardware=True, category="SSD", hype_score=9, reason="Ótimo NVMe Gen4"
            ),
            bad_offer.title: GeminiFilterResult(
                is_tech_hardware=False, category="Outro", hype_score=2, reason="Não é hardware"
            ),
        },
    )
    pipeline = DealPipeline(
        settings=settings,
        session_factory=TestSession,
        gemini_filter=fake_gemini,
        affiliate_converter=AffiliateConverter(settings),
    )

    # Run 1: one failing source + one healthy source with 2 allowed + 2 disallowed offers
    # Disallowed offers (blog / KaBuM!) MUST be discarded BEFORE calling Ollama/Gemini!
    stats1 = await pipeline.run(
        [
            FailingCollector("broken_feed"),
            StaticCollector(
                "ok_feed",
                [good_offer, bad_offer, disallowed_blog_offer, disallowed_kabum_offer],
            ),
        ],
        run_id="run-1",
    )
    assert stats1.sources_attempted == 2
    assert stats1.sources_failed == 1
    assert stats1.skipped_disallowed_store == 2
    assert stats1.saved_pending == 1
    assert stats1.saved_rejected == 1
    assert len(fake_gemini.calls) == 2
    assert disallowed_blog_offer.title not in fake_gemini.calls
    assert disallowed_kabum_offer.title not in fake_gemini.calls

    # Run 2: same SSD with only 2% price drop (392.00 > 380.00) -> MUST be skipped without calling Gemini
    slightly_cheaper = RawOffer(
        title=good_offer.title,
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B09QV692XY?fbclid=xyz",
        price=392.00,
    )
    stats2 = await pipeline.run([StaticCollector("ok_feed", [slightly_cheaper])], run_id="run-2")
    assert stats2.skipped_duplicates == 1
    assert len(fake_gemini.calls) == 2  # Gemini was not called again

    # Run 3: same SSD with 10% price drop (360.00 <= 380.00) -> MUST update offer and call Gemini
    much_cheaper = RawOffer(
        title=good_offer.title,
        store="Amazon",
        original_url="https://www.amazon.com.br/dp/B09QV692XY",
        price=360.00,
    )
    stats3 = await pipeline.run([StaticCollector("ok_feed", [much_cheaper])], run_id="run-3")
    assert stats3.updated_offers == 1
    assert len(fake_gemini.calls) == 3

    with TestSession() as db:
        saved = db.execute(select(Offer).where(Offer.title == good_offer.title)).scalar_one()
        assert saved.price == 360.00
        assert saved.old_price == 400.00
        assert saved.affiliate_url == "https://www.amazon.com.br/dp/B09QV692XY?tag=meutag-20"
        assert saved.status == OfferStatus.PENDING.value

        rejected = db.execute(select(Offer).where(Offer.title == bad_offer.title)).scalar_one()
        assert rejected.status == OfferStatus.REJECTED.value

    engine.dispose()


def test_api_endpoints_auth_ordering_and_mark_posted(tmp_path: Path) -> None:
    db_file = tmp_path / "api_test.db"
    sources_file = tmp_path / "sources.json"
    sources_file.write_text('{"sources": []}', encoding="utf-8")

    settings = Settings(
        api_key="super-secret-key",
        database_url=f"sqlite:///{db_file.as_posix()}",
        sources_file=str(sources_file),
        amazon_affiliate_tag="tag-20",
    )
    engine = create_db_engine(settings.database_url)
    init_db(engine)
    TestSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    fake_gemini = FakeGeminiFilter(settings, {})
    app = create_app(
        settings=settings,
        session_factory=TestSession,
        gemini_filter=fake_gemini,
        init_database=False,
    )

    def override_get_db():
        db: Session = TestSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    now = utc_now()
    with TestSession() as db:
        db.add_all(
            [
                Offer(
                    external_hash="hash-1",
                    title="Monitor 144Hz",
                    store="Amazon",
                    original_url="https://www.amazon.com.br/dp/B000000011",
                    affiliate_url="https://www.amazon.com.br/dp/B000000011?tag=tag-20",
                    price=899.0,
                    category="Monitor",
                    hype_score=7,
                    status=OfferStatus.PENDING.value,
                    created_at=now,
                ),
                Offer(
                    external_hash="hash-2",
                    title="RTX 4070 Super",
                    store="KaBuM!",
                    original_url="https://www.kabum.com.br/produto/999",
                    affiliate_url="https://www.kabum.com.br/produto/999",
                    price=3499.0,
                    category="GPU",
                    hype_score=10,
                    status=OfferStatus.PENDING.value,
                    created_at=now - timedelta(minutes=10),
                ),
                Offer(
                    external_hash="hash-3",
                    title="Cabo Genérico",
                    store="Amazon",
                    original_url="https://www.amazon.com.br/dp/B000000012",
                    affiliate_url="https://www.amazon.com.br/dp/B000000012?tag=tag-20",
                    price=15.0,
                    category="Outro",
                    hype_score=2,
                    status=OfferStatus.REJECTED.value,
                    created_at=now,
                ),
            ]
        )
        db.commit()

    with TestClient(app) as client:
        # 1. Health check verifies WAL mode and Gemini API
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health_data = health_resp.json()
        assert health_data["status"] == "ok"
        assert health_data["database"]["journal_mode"].lower() == "wal"
        assert health_data["gemini"]["ok"] is True

        # 2. Auth enforcement
        unauth_resp = client.get("/offers/pending")
        assert unauth_resp.status_code == 401

        headers = {"X-API-Key": "super-secret-key"}

        # 3. Pending offers ordered by hype_score DESC, created_at DESC
        pending_resp = client.get("/offers/pending?limit=5", headers=headers)
        assert pending_resp.status_code == 200
        pending_data = pending_resp.json()
        assert pending_data["count"] == 2
        assert [o["title"] for o in pending_data["offers"]] == [
            "RTX 4070 Super",
            "Monitor 144Hz",
        ]

        # 4. Mark top offer as posted
        top_offer_id = pending_data["offers"][0]["id"]
        mark_resp = client.post(f"/offers/{top_offer_id}/mark-posted", headers=headers)
        assert mark_resp.status_code == 200
        marked = mark_resp.json()["offer"]
        assert marked["status"] == "posted"
        assert marked["posted_at"] is not None

        # 5. Pending list now only returns remaining offer
        pending_after = client.get("/offers/pending?limit=5", headers=headers).json()
        assert pending_after["count"] == 1
        assert pending_after["offers"][0]["title"] == "Monitor 144Hz"

        # 6. Mark non-existent offer -> 404
        not_found = client.post("/offers/999999/mark-posted", headers=headers)
        assert not_found.status_code == 404

        # 7. Trigger scrape endpoint
        scrape_resp = client.post("/scrape/run", headers=headers)
        assert scrape_resp.status_code == 202
        assert scrape_resp.json()["sources_triggered"] == 0

        # 8. Webhook / direct offer ingestion (accepts Amazon/ML, discards blog URLs before LLM)
        fake_gemini.mapping["SSD Kingston NV3 1TB M.2 NVMe"] = GeminiFilterResult(
            is_tech_hardware=True, category="SSD", hype_score=9, reason="Excelente NVMe"
        )
        ingest_payload = {
            "offers": [
                {
                    "title": "SSD Kingston NV3 1TB M.2 NVMe",
                    "url": "https://www.amazon.com.br/dp/B0DBR3DZVD?tag=other-20",
                    "price": 349.90,
                    "old_price": 479.90,
                    "store": "Amazon",
                    "coupon": "TECH50",
                },
                {
                    "title": "Notícia de Oferta no Canaltech",
                    "url": "https://canaltech.com.br/ofertas/ssd-kingston-nv3/",
                    "price": 349.90,
                },
            ]
        }
        ingest_resp = client.post("/offers/ingest", json=ingest_payload, headers=headers)
        assert ingest_resp.status_code == 200
        ingest_data = ingest_resp.json()
        assert ingest_data["received"] == 2
        assert ingest_data["saved_pending"] == 1
        assert ingest_data["skipped_disallowed_store"] == 1
        assert len(ingest_data["offers"]) == 1
        saved = ingest_data["offers"][0]
        assert saved["title"] == "SSD Kingston NV3 1TB M.2 NVMe"
        assert saved["affiliate_url"] == "https://www.amazon.com.br/dp/B0DBR3DZVD?tag=tag-20"
        assert saved["status"] == "pending"
        assert "Notícia de Oferta no Canaltech" not in fake_gemini.calls

    engine.dispose()
