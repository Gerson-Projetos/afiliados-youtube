from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin

import httpx

from app.collectors.base import (
    BaseCollector,
    RawOffer,
    build_realistic_headers,
    extract_coupon_from_text,
    infer_store_from_url,
    is_listicle_or_guide_title,
    parse_price_value,
)
from app.collectors.url_resolver import extract_and_resolve_store_url
from app.services.affiliate import is_allowed_store_url

logger = logging.getLogger(__name__)

DEFAULT_JSON_FIELD_MAPPING: dict[str, str] = {
    "title": "title",
    "url": "url",
    "price": "price",
    "old_price": "old_price",
    "store": "store",
    "coupon": "coupon",
    "image_url": "image_url",
    "category": "category",
}


def _extract_dot_path(payload: Any, path: str | None) -> Any:
    """Safely traverse nested dicts/lists using dot notation (e.g. 'data.items.0.price')."""
    if not path:
        return payload

    current = payload
    for segment in path.split("."):
        if current is None:
            return None
        if isinstance(current, dict):
            current = current.get(segment)
        elif isinstance(current, list):
            try:
                idx = int(segment)
                current = current[idx]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


class JsonApiCollector(BaseCollector):
    """Generic async collector for public JSON/REST deal listing endpoints (Amazon BR & Mercado Livre only)."""

    async def collect(self, client: httpx.AsyncClient) -> list[RawOffer]:
        headers = build_realistic_headers(
            extra_headers=self.source.headers,
            accept="application/json, text/plain;q=0.9, */*;q=0.8",
        )
        timeout = (
            self.source.timeout
            if self.source.timeout is not None
            else httpx.USE_CLIENT_DEFAULT
        )

        if self.source.method == "POST":
            response = await client.post(
                self.source.url,
                headers=headers,
                params=self.source.params or None,
                json=self.source.body,
                timeout=timeout,
            )
        else:
            response = await client.get(
                self.source.url,
                headers=headers,
                params=self.source.params or None,
                timeout=timeout,
            )

        response.raise_for_status()
        payload = response.json()

        items = _extract_dot_path(payload, self.source.items_path)
        if not isinstance(items, list):
            raise ValueError(
                f"Expected JSON list at items_path='{self.source.items_path}' "
                f"for source '{self.name}', got {type(items).__name__}"
            )

        mapping = {**DEFAULT_JSON_FIELD_MAPPING, **self.source.mapping}
        offers: list[RawOffer] = []

        for item in items[: self.max_items]:
            if not isinstance(item, dict):
                continue
            offer = await self._parse_item(item, mapping, client=client, timeout=timeout)
            if offer is not None:
                offers.append(offer)

        logger.info(
            "JSON API collection finished",
            extra={
                "source": self.name,
                "items_seen": len(items),
                "offers_parsed": len(offers),
            },
        )
        return offers

    async def _parse_item(
        self,
        item: dict[str, Any],
        mapping: dict[str, str],
        *,
        client: httpx.AsyncClient,
        timeout: Any,
    ) -> RawOffer | None:
        raw_title = _extract_dot_path(item, mapping.get("title"))
        raw_url = _extract_dot_path(item, mapping.get("url"))
        raw_price = _extract_dot_path(item, mapping.get("price"))

        title = str(raw_title).strip() if raw_title is not None else ""
        url = str(raw_url).strip() if raw_url is not None else ""
        if not title or not url:
            return None

        if is_listicle_or_guide_title(title):
            return None

        # Fast pre-filter when the JSON item explicitly reports a store domain (e.g. Promobit store_domain)
        raw_store_domain = item.get("store_domain")
        if isinstance(raw_store_domain, str) and raw_store_domain.strip():
            candidate_host = raw_store_domain.strip().lower()
            if not candidate_host.startswith(("http://", "https://")):
                candidate_host = f"https://{candidate_host}"
            if not is_allowed_store_url(candidate_host, self.allowed_store_domains):
                return None

        if self.source.base_url and not url.startswith(("http://", "https://")):
            url = urljoin(self.source.base_url.rstrip("/") + "/", url.lstrip("/"))

        price = parse_price_value(raw_price, price_in_cents=self.source.price_in_cents)
        if price is None or price <= 0.5:
            return None

        resolved_store_url = await extract_and_resolve_store_url(
            url,
            client,
            self.allowed_store_domains,
            headers=self.source.headers,
            timeout=timeout,
        )
        if not resolved_store_url:
            logger.info(
                "Discarding JSON API item outside allowed store domains",
                extra={"source": self.name, "title": title[:120], "url": url},
            )
            return None

        raw_old_price = _extract_dot_path(item, mapping.get("old_price"))
        old_price = parse_price_value(raw_old_price, price_in_cents=self.source.price_in_cents)
        if old_price is not None and (old_price <= price or old_price <= 0.5):
            old_price = None

        raw_store = _extract_dot_path(item, mapping.get("store"))
        store = (
            infer_store_from_url(resolved_store_url, fallback="")
            or (str(raw_store).strip() if raw_store else "")
            or self.source.store
            or self.name
        )

        raw_coupon = _extract_dot_path(item, mapping.get("coupon"))
        coupon = str(raw_coupon).strip().upper() if raw_coupon else extract_coupon_from_text(title)
        if coupon == "" or (coupon and coupon.lower() in {"null", "none"}):
            coupon = None

        raw_image = _extract_dot_path(item, mapping.get("image_url"))
        image_url = str(raw_image).strip() if raw_image else None
        if image_url and not image_url.startswith(("http://", "https://")):
            img_base = self.source.image_base_url or self.source.base_url
            if img_base:
                image_url = urljoin(img_base.rstrip("/") + "/", image_url.lstrip("/"))

        raw_category = _extract_dot_path(item, mapping.get("category"))
        category = str(raw_category).strip() if raw_category else None

        return RawOffer(
            title=title[:500],
            store=store[:120],
            original_url=resolved_store_url,
            price=price,
            old_price=old_price,
            coupon=coupon[:100] if coupon else None,
            image_url=image_url,
            source_name=self.name,
            raw_category=category,
        )
