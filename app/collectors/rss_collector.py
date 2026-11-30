from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin

import feedparser
import httpx
from bs4 import BeautifulSoup

from app.collectors.base import (
    BaseCollector,
    RawOffer,
    build_realistic_headers,
    extract_coupon_from_text,
    extract_payment_and_installments_from_text,
    extract_prices_from_text,
    infer_store_from_title,
    infer_store_from_url,
    is_listicle_or_guide_title,
    parse_price_value,
)
from app.collectors.url_resolver import (
    StructuredDealMetadata,
    extract_and_resolve_store_url,
    extract_structured_deal_metadata,
)

logger = logging.getLogger(__name__)


class RSSCollector(BaseCollector):
    """Collects Amazon BR and Mercado Livre offers from public RSS/Atom feeds and aggregator articles."""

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
        discarded_non_allowed = 0
        for entry in parsed_feed.entries[: self.max_items]:
            offer = await self._parse_entry(entry, client=client, timeout=timeout)
            if offer is not None:
                offers.append(offer)
            else:
                discarded_non_allowed += 1

        logger.info(
            "RSS collection finished",
            extra={
                "source": self.name,
                "entries_seen": len(parsed_feed.entries),
                "offers_parsed": len(offers),
                "entries_skipped": discarded_non_allowed,
            },
        )
        return offers

    async def _parse_entry(
        self,
        entry: Any,
        *,
        client: httpx.AsyncClient,
        timeout: Any,
    ) -> RawOffer | None:
        raw_title = (entry.get("title") or "").strip()
        if not raw_title:
            return None

        if is_listicle_or_guide_title(raw_title):
            logger.info(
                "Skipping RSS entry that is a multi-product listicle, buying guide, or roundup",
                extra={"source": self.name, "title": raw_title[:120]},
            )
            return None

        # If the title explicitly announces a non-whitelisted store (e.g. "no KaBuM!", "na Magalu", "no AliExpress"),
        # skip immediately before fetching any pages so we never accidentally match a secondary link.
        title_store = infer_store_from_title(raw_title)
        if title_store and title_store not in {"Amazon", "Mercado Livre"}:
            logger.info(
                "Skipping RSS entry explicitly targeting non-whitelisted store in title",
                extra={"source": self.name, "title": raw_title[:120], "title_store": title_store},
            )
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

        # Check structured deal metadata in RSS HTML first (e.g. Tecnoblog widget-produto)
        deal_meta = extract_structured_deal_metadata(soup) if soup is not None else StructuredDealMetadata()
        if deal_meta.expired:
            logger.info(
                "Skipping RSS entry marked as expired deal ('Oferta encerrada')",
                extra={"source": self.name, "title": raw_title[:120]},
            )
            return None

        # Price resolution first: skip non-deal news entries before fetching article pages
        price = parse_price_value(entry.get("price") or entry.get("g_price")) or deal_meta.price
        old_price = parse_price_value(entry.get("old_price") or entry.get("regular_price")) or deal_meta.old_price
        if price is None:
            extracted_price, extracted_old = extract_prices_from_text(full_text, title=raw_title)
            price = extracted_price
            if old_price is None:
                old_price = extracted_old

        if price is None or price <= 0:
            logger.debug(
                "Skipping RSS entry without valid price",
                extra={"source": self.name, "title": raw_title[:120]},
            )
            return None

        entry_link = (entry.get("link") or "").strip()
        if entry_link and self.source.base_url and not entry_link.startswith(("http://", "https://")):
            entry_link = urljoin(self.source.base_url, entry_link)

        # Extract real Amazon BR / Mercado Livre URL (from RSS HTML or by fetching the aggregator article)
        # and follow redirects (follow_redirects=True) to obtain the clean final product URL.
        resolved_store_url = await extract_and_resolve_store_url(
            entry_link,
            client,
            self.allowed_store_domains,
            rss_soup=soup,
            headers=self.source.headers,
            timeout=timeout,
            deal_metadata=deal_meta,
        )
        if deal_meta.expired or not resolved_store_url:
            logger.info(
                "Discarding RSS entry without valid Amazon BR or Mercado Livre link",
                extra={
                    "source": self.name,
                    "title": raw_title[:120],
                    "entry_link": entry_link,
                },
            )
            return None

        # Override with verified structured deal price from intermediate offer page / widget if available
        if deal_meta.price and deal_meta.price > 0:
            if old_price is None and price > deal_meta.price:
                old_price = price
            price = deal_meta.price
        if deal_meta.old_price and deal_meta.old_price > price:
            old_price = deal_meta.old_price
        if old_price is not None and old_price <= price:
            old_price = None

        coupon = deal_meta.coupon or extract_coupon_from_text(full_text)
        image_url = self._extract_image_url(entry, soup) or deal_meta.image_url
        payment_method, installments = extract_payment_and_installments_from_text(full_text)
        # Prefer the authoritative store inferred from the final resolved store URL
        store = (
            infer_store_from_url(resolved_store_url, fallback="")
            or self.source.store
            or infer_store_from_title(raw_title)
            or self.name
        )

        raw_category: str | None = None
        tags = entry.get("tags") or []
        if tags and isinstance(tags[0], dict):
            raw_category = tags[0].get("term")

        return RawOffer(
            title=raw_title[:500],
            store=store,
            original_url=resolved_store_url,
            price=price,
            old_price=old_price,
            coupon=coupon,
            image_url=image_url,
            source_name=self.name,
            raw_category=raw_category,
            description=clean_description[:1200],
            payment_method=payment_method,
            installments=installments,
        )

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
