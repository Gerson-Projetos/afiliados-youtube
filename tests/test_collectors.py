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

AGGREGATOR_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Canaltech Ofertas</title>
    <item>
      <title>SSD NVMe 1TB em oferta por R$ 329,90 na Amazon</title>
      <link>https://canaltech.com.br/ofertas/ssd-nvme-1tb-amazon/</link>
      <description>Confira a oferta imperdível por R$ 329,90.</description>
    </item>
    <item>
      <title>Monitor Gamer 144Hz por R$ 799,90 no Mercado Livre</title>
      <link>https://canaltech.com.br/ofertas/monitor-144hz-ml/</link>
      <description>Promoção por R$ 799,90.</description>
    </item>
    <item>
      <title>Geladeira em oferta por R$ 2.199,00 na Magalu</title>
      <link>https://canaltech.com.br/ofertas/geladeira-magalu/</link>
      <description>Promoção por R$ 2.199,00 na Magazine Luiza.</description>
    </item>
  </channel>
</rss>
"""


@pytest.mark.asyncio
async def test_rss_collector_parses_price_coupon_image_and_direct_store_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://agregador.exemplo.com/rss":
            return httpx.Response(200, text=SAMPLE_RSS, headers={"Content-Type": "application/xml"})
        if url.startswith("https://www.amazon.com.br/dp/B0DBR3DZVD"):
            return httpx.Response(200, text="<html><body>Amazon Product</body></html>")
        return httpx.Response(404)

    source = SourceConfig(
        name="feed_teste",
        type="rss",
        url="https://agregador.exemplo.com/rss",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        offers = await collector.collect(client)

    assert len(offers) == 1
    offer = offers[0]
    assert offer.title == "[Amazon] SSD NVMe 1TB Kingston NV3 - R$ 349,90"
    assert offer.store == "Amazon"
    assert offer.original_url == "https://www.amazon.com.br/dp/B0DBR3DZVD"
    assert offer.price == 349.90
    assert offer.old_price == 479.90
    assert offer.coupon == "TECH50"
    assert offer.image_url == "https://cdn.exemplo.com/ssd.jpg"


@pytest.mark.asyncio
async def test_rss_collector_fetches_aggregator_article_expands_shortlinks_and_discards_non_whitelisted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://canaltech.com.br/rss/":
            return httpx.Response(200, text=AGGREGATOR_RSS, headers={"Content-Type": "application/xml"})

        # Article 1: contains amzn.to shortlink -> redirects to Amazon BR product URL with third-party tag
        if url == "https://canaltech.com.br/ofertas/ssd-nvme-1tb-amazon/":
            html = """
            <html><body>
              <a href="https://www.amazon.com.br/">Amazon Home</a>
              <a href="https://amzn.to/3ssdNV3">Comprar na Amazon</a>
            </body></html>
            """
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        if url == "https://amzn.to/3ssdNV3":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://www.amazon.com.br/SSD-Kingston-NV3/dp/B0DBR3DZVD/ref=sr_1_1?tag=canaltech-20&utm_source=rss"
                },
            )
        if url.startswith("https://www.amazon.com.br/SSD-Kingston-NV3/dp/B0DBR3DZVD"):
            return httpx.Response(200, text="<html>Amazon</html>")

        # Article 2: contains meli.la shortlink -> redirects to Mercado Livre product URL
        if url == "https://canaltech.com.br/ofertas/monitor-144hz-ml/":
            html = '<html><body><a href="https://meli.la/2monitor144">Ver no Mercado Livre</a></body></html>'
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        if url == "https://meli.la/2monitor144":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://produto.mercadolivre.com.br/MLB-55512345-monitor-144hz-_JM?matt_tool=888&utm_medium=social"
                },
            )
        if url.startswith("https://produto.mercadolivre.com.br/MLB-55512345-monitor-144hz-_JM"):
            return httpx.Response(200, text="<html>Mercado Livre</html>")

        # Article 3: only links to Magalu -> MUST be discarded completely
        if url == "https://canaltech.com.br/ofertas/geladeira-magalu/":
            html = '<html><body><a href="https://www.magazineluiza.com.br/geladeira/p/999/">Comprar na Magalu</a></body></html>'
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        if url.startswith("https://www.magazineluiza.com.br/"):
            return httpx.Response(200, text="<html>Magalu</html>")

        return httpx.Response(404)

    source = SourceConfig(
        name="canaltech_rss",
        type="rss",
        url="https://canaltech.com.br/rss/",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        offers = await collector.collect(client)

    assert len(offers) == 2

    assert offers[0].store == "Amazon"
    assert offers[0].original_url == "https://www.amazon.com.br/dp/B0DBR3DZVD"
    assert offers[0].price == 329.90

    assert offers[1].store == "Mercado Livre"
    assert offers[1].original_url == "https://produto.mercadolivre.com.br/MLB-55512345-monitor-144hz-_JM"
    assert offers[1].price == 799.90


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
async def test_json_api_collector_filters_to_amazon_and_mercadolivre_only() -> None:
    payload = {
        "data": {
            "offers": [
                {
                    "name": "Placa de Vídeo RTX 4060 8GB",
                    "link": "https://www.amazon.com.br/dp/B0C8RTX406?tag=outro-20",
                    "pricing": {"current": 179990, "before": 219990},
                    "merchant": {"title": "Amazon"},
                    "code": "GPU10",
                    "img": "https://cdn.exemplo.com/img/rtx4060.png",
                },
                {
                    "name": "Placa de Vídeo RX 7600 8GB (KaBuM - deve ser descartada)",
                    "link": "https://www.kabum.com.br/produto/rx-7600",
                    "pricing": {"current": 159990, "before": 189990},
                    "merchant": {"title": "KaBuM!"},
                },
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://api.exemplo.com/v1/deals":
            return httpx.Response(200, json=payload)
        if url.startswith("https://www.amazon.com.br/dp/B0C8RTX406"):
            return httpx.Response(200, text="<html>Amazon</html>")
        if url.startswith("https://www.kabum.com.br/"):
            return httpx.Response(200, text="<html>KaBuM!</html>")
        return httpx.Response(404)

    source = SourceConfig(
        name="api_teste",
        type="json_api",
        url="https://api.exemplo.com/v1/deals",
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

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        offers = await collector.collect(client)

    assert len(offers) == 1
    offer = offers[0]
    assert offer.store == "Amazon"
    assert offer.price == 1799.90
    assert offer.old_price == 2199.90
    assert offer.coupon == "GPU10"
    assert offer.original_url == "https://www.amazon.com.br/dp/B0C8RTX406"
    assert offer.image_url == "https://cdn.exemplo.com/img/rtx4060.png"


@pytest.mark.asyncio
async def test_rss_collector_resolves_canaltech_two_hop_ofertas_and_canalte_ch_ignoring_nav_and_prime() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Canaltech</title>
        <item>
          <title>Ryzen 7 9700X tem corte de 32% e sai por R$ 1.672,93 na Amazon</title>
          <link>https://canaltech.com.br/hardware/ryzen-7-9700x-barato-amazon/</link>
          <description>Processador de R$ 2.459,00 por R$ 1.672,93 sem cupom direto no site.</description>
        </item>
        <item>
          <title>Acer Nitro V15 com RTX 4050 por R$ 4.400,00 com cupom direto</title>
          <link>https://canaltech.com.br/notebook/acer-nitro-v15-rtx-4050/</link>
          <description>De R$ 8.999,00 por R$ 4.400,00 no site da Acer.</description>
        </item>
      </channel>
    </rss>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://canaltech.com.br/rss/":
            return httpx.Response(200, text=rss_xml, headers={"Content-Type": "application/xml"})

        # Article 1 (Amazon): nav has 4 generic ofertas.canaltech.com.br links before the real article link
        if url == "https://canaltech.com.br/hardware/ryzen-7-9700x-barato-amazon/":
            html = """
            <html><body>
              <header><nav>
                <a href="https://ofertas.canaltech.com.br/">Canaltech Ofertas</a>
                <a href="https://ofertas.canaltech.com.br/categorias/">Categorias de Ofertas</a>
                <a href="https://ofertas.canaltech.com.br/cupom-de-desconto/">Cupom de Desconto</a>
                <a href="https://ofertas.canaltech.com.br/grupos-de-oferta/?utm_source=canaltech">Grupos de Oferta</a>
              </nav></header>
              <article>
                <p>Confira a oferta:</p>
                <a href="https://ofertas.canaltech.com.br/processador-amd-ryzen-7-9700x/?utm_source=ctup">
                  Compre o AMD Ryzen 7 9700X por R$ 1.672,93 na Amazon
                </a>
              </article>
            </body></html>
            """
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        # Intermediate ofertas.canaltech.com.br page has Amazon Prime footer links + canalte.ch CTA
        if url.startswith("https://ofertas.canaltech.com.br/processador-amd-ryzen-7-9700x/"):
            html = """
            <html><body>
              <main>
                <a href="https://www.amazon.com.br/prime?&tag=canaltech-ofertas-20">Assine Prime</a>
                <a href="https://www.amazon.com.br/associadosprime?tag=canaltech-netflix-20">Clique aqui</a>
                <a href="https://canalte.ch/op2/6d03">Ir para a loja</a>
              </main>
            </body></html>
            """
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        if url == "https://canalte.ch/op2/6d03":
            return httpx.Response(
                301,
                headers={
                    "Location": "https://www.amazon.com.br/PROCESSADOR-AM5-RYZEN-7-9700X/dp/B0D6NMDNNX/?&tag=canaltech-ofertas-20"
                },
            )

        # Article 2 (Acer store via Awin): must be discarded because br-store.acer.com is not in whitelist
        if url == "https://canaltech.com.br/notebook/acer-nitro-v15-rtx-4050/":
            html = """
            <html><body>
              <article>
                <a href="https://ofertas.canaltech.com.br/notebook-acer-nitro-v15/?utm_source=ctup">
                  Compre o Acer Nitro V15 no site da Acer
                </a>
              </article>
            </body></html>
            """
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        if url.startswith("https://ofertas.canaltech.com.br/notebook-acer-nitro-v15/"):
            html = '<html><body><main><a href="https://canalte.ch/op2/6cyj">Ir para a loja</a></main></body></html>'
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

        if url == "https://canalte.ch/op2/6cyj":
            return httpx.Response(
                301,
                headers={
                    "Location": "https://www.awin1.com/cread.php?awinmid=18878&ued=https%3A%2F%2Fbr-store.acer.com%2Fnotebook-acer-nitro-v15%2Fp"
                },
            )

        if url.startswith("https://www.awin1.com/"):
            return httpx.Response(
                302,
                headers={"Location": "https://br-store.acer.com/notebook-acer-nitro-v15/p"},
            )

        if url.startswith("https://br-store.acer.com/"):
            return httpx.Response(200, text="<html>Acer Store</html>")

        return httpx.Response(404)

    source = SourceConfig(
        name="canaltech_rss",
        type="rss",
        url="https://canaltech.com.br/rss/",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        offers = await collector.collect(client)

    assert len(offers) == 1
    offer = offers[0]
    assert offer.store == "Amazon"
    assert offer.original_url == "https://www.amazon.com.br/dp/B0D6NMDNNX"
    assert offer.price == 1672.93
    assert offer.old_price == 2459.0
    assert offer.coupon is None  # "cupom direto" must NOT be extracted as a coupon code


@pytest.mark.asyncio
async def test_rss_collector_resolves_tecno_click_refresh_header_to_mercadolivre() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Tecnoblog</title>
        <item>
          <title>Air Fryer Oven 12L cai para R$ 499,90 na Black Friday</title>
          <link>https://tecnoblog.net/achados/air-fryer-oven-12l-oferta/</link>
          <description><![CDATA[
            <p>De R$ 799,90 por R$ 499,90 em até 10x sem juros.</p>
            <a href="https://tecno.click/af12">Comprar em oferta</a>
          ]]></description>
        </item>
      </channel>
    </rss>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://tecnoblog.net/feed/":
            return httpx.Response(200, text=rss_xml, headers={"Content-Type": "application/rss+xml"})
        if url == "https://tecno.click/af12":
            return httpx.Response(
                301,
                headers={
                    "refresh": "1; URL=https://www.mercadolivre.com.br/air-fryer-oven-12l/p/MLB66090322?matt_tool=88130552&matt_word=tecnoblog"
                },
            )
        return httpx.Response(404)

    source = SourceConfig(
        name="tecnoblog_rss",
        type="rss",
        url="https://tecnoblog.net/feed/",
    )
    collector = RSSCollector(source)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        offers = await collector.collect(client)

    assert len(offers) == 1
    assert offers[0].store == "Mercado Livre"
    assert offers[0].original_url == "https://www.mercadolivre.com.br/air-fryer-oven-12l/p/MLB66090322"
    assert offers[0].price == 499.90
    assert offers[0].old_price == 799.90
