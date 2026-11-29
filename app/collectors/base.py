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
    r"(?:\bde\b|vendido(?:\s+normalmente)?\s+por|normalmente\s+(?:vendid[oa]|encontrad[oa]|comercializad[oa]|aparece(?:\s+nas\s+lojas)?)\s+(?:por|na\s+faixa\s+dos?|na\s+casa\s+dos?)|pre[cç]o\s+original(?:\s+do\s+produto)?\s+(?:[eé]|\bde\b))\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r".{0,120}?(?:\bpor\b(?:\s+apenas)?|\bcai(?:u|\s+para)?|\bcaindo\s+para|\bdespenca(?:ndo)?\s+para|\bdesaba(?:\s+para)?|\bsai(?:ndo)?\s+por(?:\s+apenas)?|\baparece(?:\s+agora)?[^.]{0,30}?\bpor\b|\bpara\s+apenas)\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE | re.DOTALL,
)

# Explicit deal price announcements (e.g. "por apenas R$ 6.756,64", "cai para R$ 561", "Compre ... por R$ 1.672,93")
_DEAL_CURRENT_PRICE_RE = re.compile(
    r"(?:por\s+apenas|para\s+apenas|menor\s+valor\s+hist[oó]rico\s*:\s*apenas|desaba\s+para(?:\s+apenas)?|despencou\s+para(?:\s+apenas)?|cai(?:u)?\s+para(?:\s+apenas)?|caindo\s+para(?:\s+apenas)?|sai(?:ndo)?\s+por(?:\s+apenas)?|compre\s+[^.!?\n]{3,80}?\s+por(?:\s+apenas)?|garanta\s+[^.!?\n]{3,80}?\s+por(?:\s+apenas)?)\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)

# Explicit reference/original price announcements (e.g. "preço original é R$ 749", "cobrados na loja oficial R$ 9.399", "faixa dos R$ 1.400")
_DEAL_OLD_PRICE_RE = re.compile(
    r"(?:pre[cç]o\s+original[^.!?\n]{0,25}?R\$\s*|normalmente\s+(?:vendid[oa]|encontrad[oa]|comercializad[oa]|custa|aparece)[^.!?\n]{0,35}?R\$\s*|em\s+compara[cç][aã]o\s+aos\s+R\$\s*|frente\s+aos\s+R\$\s*)\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)

# Contexts where an R$ amount is NOT the product's price (savings/discount amount, installment value, or price ceiling)
_NON_PRICE_CONTEXT_RE = re.compile(
    r"(?:"
    r"economi(?:a|zando|ze|zar)(?:\s+\w+){0,4}\s*(?:de\s+|mais\s+de\s+|quase\s+|cerca\s+de\s+)?|"
    r"desconto(?:\s+direto|\s+máx|\s+m[aá]ximo)?\s+de\s*(?:cerca\s+de\s+|mais\s+de\s+|quase\s+)?|"
    r"abatimento\s+de\s+|"
    r"menos\s+de\s+|abaixo\s+de\s+|at[eé]\s+|a\s+partir\s+de\s+|compra\s+m[ií]nima\s*:?\s*|acima\s+de\s+|"
    r"\b\d{1,2}\s*x\s*(?:de\s+|sem\s+juros\s+de\s+)?|"
    r"parcela(?:s|do|mento)?\s+(?:de\s+|em\s+\d{1,2}x\s+de\s+)"
    r")R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"|"
    r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(?:off\b|de\s+desconto\b|de\s+economia\b|economizados\b)",
    re.IGNORECASE,
)

# Titles that indicate multi-product listicles, buying guides, or generic coupon roundups rather than a single deal
_LISTICLE_OR_GUIDE_TITLE_RE = re.compile(
    r"(?:"
    r"^\s*\d+\s+(?:melhores|op[cç][oõ]es|modelos|itens|produtos|motivos|dicas)\b|"
    r"\bmelhores\s+(?:placas\s+de\s+v[ií]deo|notebooks|processadores|monitores|celulares|smartphones|headsets|teclados|mouses|ssd|tvs|smart\s+tvs|fechaduras|rob[oô]s|air\s+fryers|ofertas|descontos)\b|"
    r"\bsele[cç][aã]o\s+especial\b|"
    r"\bveja\s+melhores\s+ofertas\b|"
    r"\bguia\s+de\s+compras\b|"
    r"\bcomo\s+come[cç]ar\s+sua\s+casa\s+inteligente\b|"
    r"^\s*cupons?\s+(?:da|do|de|para)\b|"
    r"\bdescontos\s+de\s+at[eé]\s+\d+%\s*;\s*veja\b|"
    r"^\s*review\s+"
    r")",
    re.IGNORECASE,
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
    image_base_url: str | None = None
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
    description: str = ""
    payment_method: str = "no pix"
    installments: str | None = None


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


def is_listicle_or_guide_title(title: str) -> bool:
    """Return True if an article title represents a multi-item buying guide, listicle, or roundup rather than a single product deal."""
    if not title:
        return False
    return bool(_LISTICLE_OR_GUIDE_TITLE_RE.search(title.strip()))


def extract_prices_from_text(text: str, *, title: str = "") -> tuple[float | None, float | None]:
    """Extract (price, old_price) from Portuguese deal titles/descriptions while ignoring savings, installments, and price ceilings."""
    if not text:
        return None, None

    # 1. Identify spans that correspond to discount/savings amounts, installments ("7x de R$ 53,90"), or ceilings ("menos de R$ 1.000")
    ignored_spans: list[tuple[int, int]] = [m.span() for m in _NON_PRICE_CONTEXT_RE.finditer(text)]

    def _is_ignored(pos: int) -> bool:
        return any(start <= pos < end for start, end in ignored_spans)

    # 2. Check explicit "De R$ X por R$ Y" / "Vendido normalmente por R$ X ... cai para R$ Y" (only when neither price is in an ignored span)
    for old_new_match in _OLD_NEW_PRICE_RE.finditer(text):
        if _is_ignored(old_new_match.start(1)) or _is_ignored(old_new_match.start(2)):
            continue
        old_val = parse_price_value(old_new_match.group(1))
        new_val = parse_price_value(old_new_match.group(2))
        if new_val:
            if old_val and old_val > new_val:
                return new_val, old_val
            return new_val, None

    # 3. Check title for an explicit deal price (excluding "menos de R$ X" / "R$ X OFF")
    if title:
        title_ignored = [m.span() for m in _NON_PRICE_CONTEXT_RE.finditer(title)]
        title_prices = [
            parse_price_value(m.group(1))
            for m in _BRL_PRICE_RE.finditer(title)
            if not any(s <= m.start() < e for s, e in title_ignored)
        ]
        valid_title_prices = [p for p in title_prices if p is not None and p > 0]
    else:
        valid_title_prices = []

    # 4. Look for explicit current deal price phrases ("por apenas R$ X", "cai para R$ X", "Compre ... por R$ X")
    explicit_current: list[float] = []
    for m in _DEAL_CURRENT_PRICE_RE.finditer(text):
        if not _is_ignored(m.start()):
            val = parse_price_value(m.group(1))
            if val is not None and val > 0:
                explicit_current.append(val)

    explicit_old: list[float] = []
    for m in _DEAL_OLD_PRICE_RE.finditer(text):
        if not _is_ignored(m.start()):
            val = parse_price_value(m.group(1))
            if val is not None and val > 0:
                explicit_old.append(val)

    if valid_title_prices or explicit_current:
        current_price = valid_title_prices[0] if valid_title_prices else explicit_current[0]
        higher_candidates = [p for p in explicit_old if p > current_price]
        if not higher_candidates:
            all_filtered = [
                parse_price_value(m.group(1))
                for m in _BRL_PRICE_RE.finditer(text)
                if not _is_ignored(m.start())
            ]
            higher_candidates = [p for p in all_filtered if p is not None and p > current_price]
        old_price = max(higher_candidates) if higher_candidates else None
        return current_price, old_price

    # 5. Fallback: collect all non-ignored R$ mentions in the text
    valid_prices: list[float] = []
    for m in _BRL_PRICE_RE.finditer(text):
        if _is_ignored(m.start()):
            continue
        p = parse_price_value(m.group(1))
        if p is not None and p > 0:
            valid_prices.append(p)

    if not valid_prices:
        return None, None
    if len(valid_prices) == 1:
        return valid_prices[0], None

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


_INSTALLMENT_SUMMARY_RE = re.compile(
    r"((?:at[eé]\s+)?\d{1,2}\s*x(?:\s+de\s+R\$\s*(?:\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?))?(?:\s+sem\s+juros)?)",
    re.IGNORECASE,
)


def extract_payment_and_installments_from_text(text: str) -> tuple[str, str | None]:
    """Detect whether deal price is Pix/à vista and extract installment terms if mentioned."""
    if not text:
        return "no pix", None
    lower = text.lower()
    if "no pix" in lower or "via pix" in lower:
        payment = "no pix"
    elif "à vista" in lower or "a vista" in lower:
        payment = "à vista"
    else:
        payment = "no pix"

    installments: str | None = None
    for m in _INSTALLMENT_SUMMARY_RE.finditer(text):
        candidate = re.sub(r"\s+", " ", m.group(1)).strip()
        if "sem juros" in candidate.lower() or "R$" in candidate or "r$" in candidate:
            installments = candidate
            break
    return payment, installments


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
