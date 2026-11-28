from __future__ import annotations

import random
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from app.config import DEFAULT_ALLOWED_STORE_DOMAINS


REALISTIC_USER_AGENTS: tuple[str, ...] = (
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
        "Gecko/20100101 Firefox/133.0"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
)

_BRL_PRICE_RE = re.compile(
    r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)

_OLD_NEW_PRICE_RE = re.compile(
    r"de\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r".{0,40}?por\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE | re.DOTALL,
)

_COUPON_RE = re.compile(
    r"(?:cupom|c[oó]digo|voucher)\s*[:\-]?\s*([A-Z0-9][A-Z0-9_-]{2,24})\b",
    re.IGNORECASE,
)

_KNOWN_STORES: dict[str, str] = {
    "amazon.com.br": "Amazon",
    "amzn.to": "Amazon",
    "kabum.com.br": "KaBuM!",
    "pichau.com.br": "Pichau",
    "terabyteshop.com.br": "Terabyte",
    "mercadolivre.com.br": "Mercado Livre",
    "mercadolivre.com": "Mercado Livre",
    "meli.la": "Mercado Livre",
    "shopee.com.br": "Shopee",
    "magazineluiza.com.br": "Magalu",
    "magalu.com": "Magalu",
    "magazinevoce.com.br": "Magalu",
    "casasbahia.com.br": "Casas Bahia",
    "fastshop.com.br": "Fast Shop",
    "aliexpress.com": "AliExpress",
    "dell.com": "Dell",
    "lenovo.com": "Lenovo",
    "samsung.com": "Samsung",
    "acer.com": "Acer",
}

_TITLE_STORE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("mercado livre", "Mercado Livre"),
    ("amazon", "Amazon"),
    ("kabum", "KaBuM!"),
    ("terabyte", "Terabyte"),
    ("pichau", "Pichau"),
    ("magalu", "Magalu"),
    ("magazine luiza", "Magalu"),
    ("aliexpress", "AliExpress"),
    ("shopee", "Shopee"),
    ("casas bahia", "Casas Bahia"),
    ("fast shop", "Fast Shop"),
)


def infer_store_from_title(title: str) -> str | None:
    """Infer merchant name from deal title if present (e.g. '... no Mercado Livre')."""
    if not title:
        return None
    lower = title.lower()
    for kw, store_name in _TITLE_STORE_KEYWORDS:
        if kw in lower:
            return store_name
    return None


class SourceConfig(BaseModel):
    """Configuration schema for an individual offer source."""

    name: str
    type: Literal["rss", "json_api"]
    url: str
    enabled: bool = True
    store: str | None = None
    method: Literal["GET", "POST"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    body: dict[str, Any] | None = None
    items_path: str = ""
    mapping: dict[str, str] = Field(default_factory=dict)
    price_in_cents: bool = False
    base_url: str | None = None
    max_items: int | None = None
    timeout: float | None = None


@dataclass(slots=True)
class RawOffer:
    """Normalized raw deal emitted by any collector before filtering and monetization."""

    title: str
    store: str
    original_url: str
    price: float
    old_price: float | None = None
    coupon: str | None = None
    image_url: str | None = None
    source_name: str = ""
    raw_category: str | None = None


def build_realistic_headers(
    extra_headers: dict[str, str] | None = None,
    accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
) -> dict[str, str]:
    """Build browser-like HTTP headers to reduce 403 blocks on public feeds and APIs."""
    headers = {
        "User-Agent": random.choice(REALISTIC_USER_AGENTS),
        "Accept": accept,
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "DNT": "1",
        "Connection": "keep-alive",
    }
    if extra_headers:
        headers.update(extra_headers)
    return headers


def parse_price_value(value: Any, *, price_in_cents: bool = False) -> float | None:
    """Parse numeric or Brazilian currency strings (e.g. 'R$ 1.899,90') into float."""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        parsed = float(value)
        if price_in_cents:
            parsed = parsed / 100.0
        return round(parsed, 2) if parsed > 0 else None

    text = str(value).strip()
    if not text:
        return None

    # Remove currency prefix and whitespace
    cleaned = re.sub(r"[^\d.,]", "", text)
    if not cleaned:
        return None

    # Handle Brazilian format ("1.899,90" or "899,90") vs US format ("1,899.90" or "899.90")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            # 1.899,90 -> 1899.90
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            # 1,899.90 -> 1899.90
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) in (1, 2):
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif cleaned.count(".") > 1:
        # e.g. "1.299.000"
        cleaned = cleaned.replace(".", "")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts[-1]) == 3 and len(parts[0]) <= 3:
            # e.g. "1.299" in BR notation -> 1299
            cleaned = cleaned.replace(".", "")

    try:
        parsed = float(cleaned)
    except ValueError:
        return None

    if price_in_cents:
        parsed = parsed / 100.0

    return round(parsed, 2) if parsed > 0 else None


def extract_prices_from_text(text: str) -> tuple[float | None, float | None]:
    """Extract (price, old_price) from Portuguese deal titles/descriptions."""
    if not text:
        return None, None

    old_new_match = _OLD_NEW_PRICE_RE.search(text)
    if old_new_match:
        old_val = parse_price_value(old_new_match.group(1))
        new_val = parse_price_value(old_new_match.group(2))
        if new_val:
            if old_val and old_val > new_val:
                return new_val, old_val
            return new_val, None

    matches = [parse_price_value(m.group(1)) for m in _BRL_PRICE_RE.finditer(text)]
    valid_prices = [p for p in matches if p is not None and p > 0]
    if not valid_prices:
        return None, None
    if len(valid_prices) == 1:
        return valid_prices[0], None

    # If multiple R$ values appear, assume the lowest positive value is the current deal price
    # and the highest value (if greater) is the reference/old price.
    current_price = min(valid_prices)
    highest_price = max(valid_prices)
    old_price = highest_price if highest_price > current_price else None
    return current_price, old_price


_COUPON_STOPWORDS: frozenset[str] = frozenset(
    {
        "APLICADO",
        "AQUI",
        "ATIVO",
        "COM",
        "DA",
        "DE",
        "DESCONTO",
        "DIRETO",
        "DISPONIVEL",
        "DO",
        "ESPECIAL",
        "ESTA",
        "EXCLUSIVO",
        "GRATIS",
        "LOJA",
        "NA",
        "NO",
        "OFICIAL",
        "PARA",
        "PIX",
        "POR",
        "QUE",
        "SEM",
        "SITE",
        "TEM",
    }
)


def extract_coupon_from_text(text: str) -> str | None:
    """Extract coupon code if explicitly announced in deal text."""
    if not text:
        return None
    match = _COUPON_RE.search(text)
    if not match:
        return None
    candidate = match.group(1).strip().upper()
    # Ignore false positives like common Portuguese words (e.g. "cupom direto no site")
    if candidate in _COUPON_STOPWORDS:
        return None
    return candidate


def infer_store_from_url(url: str, fallback: str = "Desconhecida") -> str:
    """Resolve friendly store name from a product or deal URL."""
    try:
        hostname = (urlparse(url).hostname or "").lower()
    except ValueError:
        return fallback

    if hostname.startswith("www."):
        hostname = hostname[4:]

    for domain, store_name in _KNOWN_STORES.items():
        if hostname == domain or hostname.endswith(f".{domain}"):
            return store_name

    if hostname:
        root_label = hostname.split(".")[0]
        if root_label:
            return root_label.capitalize()

    return fallback


class BaseCollector(ABC):
    """Abstract base class for all deal source collectors."""

    def __init__(
        self,
        source: SourceConfig,
        default_max_items: int = 30,
        allowed_store_domains: Iterable[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    ) -> None:
        self.source = source
        self.default_max_items = default_max_items
        self.allowed_store_domains: tuple[str, ...] = tuple(allowed_store_domains)

    @property
    def name(self) -> str:
        return self.source.name

    @property
    def max_items(self) -> int:
        return self.source.max_items or self.default_max_items

    @abstractmethod
    async def collect(self, client: httpx.AsyncClient) -> list[RawOffer]:
        """Fetch and parse raw offers from this source."""
