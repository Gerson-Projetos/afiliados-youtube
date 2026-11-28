from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
from bs4 import BeautifulSoup

from app.collectors.base import (
    BaseCollector,
    RawOffer,
    build_realistic_headers,
    extract_coupon_from_text,
    extract_prices_from_text,
    infer_store_from_title,
    infer_store_from_url,
    parse_price_value,
)

logger = logging.getLogger(__name__)


class RSSCollector(BaseCollector):
    """Collects tech/hardware offers from public RSS or Atom feeds."""

    async def collect(self, client: httpx.AsyncClient) -> list[RawOffer]:
        headers = build_realistic_headers(
            extra_headers=self.source.headers,
            accept="application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.7",
        )
        timeout = (
            self.source.timeout
            if self.source.timeout is not None
            else httpx.USE_CLIENT_DEFAULT
        )
        response = await client.get(
            self.source.url,
            headers=headers,
            params=self.source.params or None,
            timeout=timeout,
        )
        response.raise_for_status()

        content_type = response.headers.get("content-type", "").lower()
        body_preview = response.text[:1000].lower()
        if (
            "cf-mitigated" in response.headers
            or "challenges.cloudflare.com" in body_preview
            or "<title>just a moment...</title>" in body_preview
        ):
            raise ValueError(
                f"Source '{self.name}' is blocked by Cloudflare Bot Protection/Challenge (Turnstile) and returned HTML instead of an RSS XML feed."
            )

        if (
            "text/html" in content_type
            or body_preview.strip().startswith("<!doctype html")
            or body_preview.strip().startswith("<html")
        ) and not ("<rss" in body_preview or "<feed" in body_preview):
            raise ValueError(
                f"Source '{self.name}' returned an HTML page instead of an RSS/Atom XML feed (Content-Type: {content_type})."
            )

        parsed_feed = feedparser.parse(response.text)
        if parsed_feed.bozo and not parsed_feed.entries:
            raise ValueError(
                f"Failed to parse RSS/Atom feed '{self.name}': {parsed_feed.bozo_exception}"
            )

        offers: list[RawOffer] = []
        for entry in parsed_feed.entries[: self.max_items]:
            offer = self._parse_entry(entry)
            if offer is not None:
                offers.append(offer)

        logger.info(
            "RSS collection finished",
            extra={
                "source": self.name,
                "entries_seen": len(parsed_feed.entries),
                "offers_parsed": len(offers),
            },
        )
        return offers

    def _parse_entry(self, entry: Any) -> RawOffer | None:
        raw_title = (entry.get("title") or "").strip()
        if not raw_title:
            return None

        html_chunks: list[str] = []
        if entry.get("summary"):
            html_chunks.append(str(entry["summary"]))
        for content_item in entry.get("content", []) or []:
            if isinstance(content_item, dict) and content_item.get("value"):
                html_chunks.append(str(content_item["value"]))

        combined_html = "\n".join(html_chunks)
        soup = BeautifulSoup(combined_html, "html.parser") if combined_html else None
        clean_description = soup.get_text(" ", strip=True) if soup else ""
        full_text = f"{raw_title} {clean_description}".strip()

        # Resolve offer link: prefer direct merchant link embedded in HTML if feed entry links to aggregator
        entry_link = (entry.get("link") or "").strip()
        original_url = self._extract_best_url(entry_link, soup)
        if not original_url:
            return None

        # Price resolution: explicit RSS price tag first, then text regex extraction
        price = parse_price_value(entry.get("price") or entry.get("g_price"))
        old_price = parse_price_value(entry.get("old_price") or entry.get("regular_price"))
        if price is None:
            extracted_price, extracted_old = extract_prices_from_text(full_text)
            price = extracted_price
            if old_price is None:
                old_price = extracted_old

        if price is None or price <= 0:
            logger.debug(
                "Skipping RSS entry without valid price",
                extra={"source": self.name, "title": raw_title[:120]},
            )
            return None

        coupon = extract_coupon_from_text(full_text)
        image_url = self._extract_image_url(entry, soup)
        store_from_title = infer_store_from_title(raw_title)
        store = self.source.store or store_from_title or infer_store_from_url(original_url, fallback=self.name)

        raw_category: str | None = None
        tags = entry.get("tags") or []
        if tags and isinstance(tags[0], dict):
            raw_category = tags[0].get("term")

        return RawOffer(
            title=raw_title[:500],
            store=store,
            original_url=original_url,
            price=price,
            old_price=old_price,
            coupon=coupon,
            image_url=image_url,
            source_name=self.name,
            raw_category=raw_category,
        )

    def _extract_best_url(self, entry_link: str, soup: BeautifulSoup | None) -> str:
        """Prefer a direct known retail URL inside HTML if the RSS entry points to an aggregator."""
        if soup is not None:
            known_retail_hosts = (
                "amazon.com.br",
                "amzn.to",
                "kabum.com.br",
                "pichau.com.br",
                "terabyteshop.com.br",
                "mercadolivre.com.br",
                "mercadolivre.com",
                "shopee.com.br",
                "magazineluiza.com.br",
                "magazinevoce.com.br",
                "casasbahia.com.br",
                "fastshop.com.br",
                "aliexpress.com",
            )
            aggregator_deal_hosts = (
                "ofertas.canaltech.com.br",
            )
            aggregator_link: str | None = None
            for anchor in soup.find_all("a", href=True):
                href = str(anchor["href"]).strip()
                if not href.startswith(("http://", "https://")):
                    continue
                host = (urlparse(href).hostname or "").lower()
                if any(host == d or host.endswith(f".{d}") for d in known_retail_hosts):
                    return href
                if any(host == d or host.endswith(f".{d}") for d in aggregator_deal_hosts) and aggregator_link is None:
                    aggregator_link = href

            if aggregator_link:
                return aggregator_link

        if entry_link:
            if self.source.base_url and not entry_link.startswith(("http://", "https://")):
                return urljoin(self.source.base_url, entry_link)
            return entry_link
        return ""

    @staticmethod
    def _extract_image_url(entry: Any, soup: BeautifulSoup | None) -> str | None:
        for media_key in ("media_content", "media_thumbnail"):
            media_list = entry.get(media_key) or []
            for item in media_list:
                if isinstance(item, dict) and item.get("url"):
                    return str(item["url"]).strip()

        for enclosure in entry.get("enclosures") or []:
            if isinstance(enclosure, dict):
                href = enclosure.get("href") or enclosure.get("url")
                mime = str(enclosure.get("type") or "")
                if href and (not mime or mime.startswith("image/")):
                    return str(href).strip()

        if soup is not None:
            img = soup.find("img", src=True)
            if img and img.get("src"):
                src = str(img["src"]).strip()
                if src.startswith(("http://", "https://")):
                    return src

        return None
