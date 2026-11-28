from __future__ import annotations

import httpx
import pytest

from app.collectors.base import SourceConfig
from app.collectors.json_api_collector import JsonApiCollector
from app.collectors.rss_collector import RSSCollector

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Ofertas Tech BR</title>
    <item>
      <title>[Amazon] SSD NVMe 1TB Kingston NV3 - R$ 349,90</title>
      <link>https://agregador.exemplo.com/post/123</link>
      <description><![CDATA[
        <p>De R$ 479,90 por R$ 349,90 usando Cupom: TECH50</p>
        <img src="https://cdn.exemplo.com/ssd.jpg" />
        <a href="https://www.amazon.com.br/dp/B0DBR3DZVD?tag=terceiro-20">Ir para Amazon</a>
      ]]></description>
    </item>
    <item>
      <title>Artigo sem preço no texto</title>
      <link>https://agregador.exemplo.com/post/124</link>
      <description>Apenas uma notícia de hardware.</description>
    </item>
  </channel>
</rss>
"""


@pytest.mark.asyncio
async def test_rss_collector_parses_price_coupon_image_and_direct_store_url() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=SAMPLE_RSS, headers={"Content-Type": "application/xml"})
    )
    source = SourceConfig(
        name="feed_teste",
        type="rss",
        url="https://agregador.exemplo.com/rss",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=transport) as client:
        offers = await collector.collect(client)

    assert len(offers) == 1
    offer = offers[0]
    assert offer.title == "[Amazon] SSD NVMe 1TB Kingston NV3 - R$ 349,90"
    assert offer.store == "Amazon"
    assert offer.original_url == "https://www.amazon.com.br/dp/B0DBR3DZVD?tag=terceiro-20"
    assert offer.price == 349.90
    assert offer.old_price == 479.90
    assert offer.coupon == "TECH50"
    assert offer.image_url == "https://cdn.exemplo.com/ssd.jpg"


@pytest.mark.asyncio
async def test_rss_collector_raises_when_cloudflare_challenge_detected() -> None:
    html_challenge = "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body><script src='https://challenges.cloudflare.com/turnstile'></script></body></html>"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=html_challenge, headers={"Content-Type": "text/html", "cf-mitigated": "challenge"})
    )
    source = SourceConfig(
        name="feed_bloqueado",
        type="rss",
        url="https://bloqueado.exemplo.com/rss",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="blocked by Cloudflare Bot Protection"):
            await collector.collect(client)


@pytest.mark.asyncio
async def test_rss_collector_raises_when_html_page_returned_instead_of_xml() -> None:
    html_page = "<!DOCTYPE html><html><body><h1>404 Not Found</h1></body></html>"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=html_page, headers={"Content-Type": "text/html"})
    )
    source = SourceConfig(
        name="feed_html",
        type="rss",
        url="https://site.exemplo.com/pagina-html",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="returned an HTML page instead of an RSS/Atom XML feed"):
            await collector.collect(client)


@pytest.mark.asyncio
async def test_json_api_collector_supports_nested_paths_and_cents() -> None:
    payload = {
        "data": {
            "offers": [
                {
                    "name": "Placa de Vídeo RTX 4060 8GB",
                    "link": "/produto/rtx-4060",
                    "pricing": {"current": 179990, "before": 219990},
                    "merchant": {"title": "KaBuM!"},
                    "code": "GPU10",
                    "img": "/img/rtx4060.png",
                }
            ]
        }
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    source = SourceConfig(
        name="api_teste",
        type="json_api",
        url="https://api.exemplo.com/v1/deals",
        base_url="https://www.kabum.com.br",
        items_path="data.offers",
        price_in_cents=True,
        mapping={
            "title": "name",
            "url": "link",
            "price": "pricing.current",
            "old_price": "pricing.before",
            "store": "merchant.title",
            "coupon": "code",
            "image_url": "img",
        },
    )
    collector = JsonApiCollector(source)

    async with httpx.AsyncClient(transport=transport) as client:
        offers = await collector.collect(client)

    assert len(offers) == 1
    offer = offers[0]
    assert offer.store == "KaBuM!"
    assert offer.price == 1799.90
    assert offer.old_price == 2199.90
    assert offer.coupon == "GPU10"
    assert offer.original_url == "https://www.kabum.com.br/produto/rtx-4060"
    assert offer.image_url == "https://www.kabum.com.br/img/rtx4060.png"
