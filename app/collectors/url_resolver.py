from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from app.collectors.base import build_realistic_headers, parse_price_value
from app.config import DEFAULT_ALLOWED_STORE_DOMAINS
from app.services.affiliate import (
    clean_url,
    is_allowed_store_url,
    is_final_store_url,
    is_shortener_url,
)

logger = logging.getLogger(__name__)

# Query parameter names commonly used by affiliate networks & news aggregators to wrap target URLs
_REDIRECT_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "u",
        "ued",
        "redirect",
        "redirect_url",
        "dest",
        "destination",
        "target",
        "link",
        "to",
        "ulp",
        "mpre",
        "href",
    }
)

# Shorteners & affiliate redirectors that immediately redirect (HTTP 3xx / Refresh) to the store
_DIRECT_REDIRECTOR_HOSTS: tuple[str, ...] = (
    "canalte.ch",
    "tecno.click",
    "amzn.to",
    "meli.la",
    "curt.link",
    "adrena.click",
    "lmdee.link",
    "awin1.com",
    "lomadee.com",
    "redir.lomadee.com",
    "bit.ly",
    "tidd.ly",
    "cutt.ly",
    "tinyurl.com",
    "encurtador.com.br",
    "is.gd",
    "rebrand.ly",
)

_REFRESH_URL_RE = re.compile(r"url\s*=\s*['\"]?([^'\";\s>]+)", re.IGNORECASE)
_NEXT_CARD_PRICE_RE = re.compile(
    r'\\"price\\":\s*\\"(R\$\s*[\d.,]+)\\",\s*\\"eyebrow\\":\s*\\"([^\\"]*)\\"',
    re.IGNORECASE,
)


@dataclass(slots=True)
class StructuredDealMetadata:
    """Verified deal price, old price, coupon, or product name extracted from structured widgets/JSON-LD."""

    price: float | None = None
    old_price: float | None = None
    coupon: str | None = None
    product_title: str | None = None
    image_url: str | None = None
    expired: bool = False


def extract_structured_deal_metadata(soup: BeautifulSoup | None, raw_html: str = "") -> StructuredDealMetadata:
    """Extract authoritative deal price, old_price, and coupon from Tecnoblog widgets or Canaltech Ofertas JSON-LD."""
    meta = StructuredDealMetadata()
    if soup is None and not raw_html:
        return meta

    # 1. Tecnoblog Achados structured widget (<div class="widget-produto">)
    if soup is not None:
        widget = soup.find("div", class_="widget-produto")
        if isinstance(widget, Tag):
            widget_text = widget.get_text(" ", strip=True).lower()
            if "oferta encerrada" in widget_text or "esse preço acabou" in widget_text:
                meta.expired = True
                return meta

            price_anchor = widget.find("a", class_="price")
            if isinstance(price_anchor, Tag):
                parsed_p = parse_price_value(price_anchor.get_text(" ", strip=True))
                if parsed_p and parsed_p > 0:
                    meta.price = parsed_p

            strike_tag = widget.find("s")
            if isinstance(strike_tag, Tag):
                parsed_old = parse_price_value(strike_tag.get_text(" ", strip=True))
                if parsed_old and parsed_old > 0:
                    meta.old_price = parsed_old

            cupom_span = widget.find("span", class_="cupom_container")
            if isinstance(cupom_span, Tag):
                code = cupom_span.get_text(" ", strip=True).strip().upper()
                if code and len(code) >= 3:
                    meta.coupon = code

            info_div = widget.find("div", class_="widget-info")
            if isinstance(info_div, Tag):
                title_anchor = info_div.find("a", class_="title")
                if isinstance(title_anchor, Tag):
                    t_text = title_anchor.get_text(" ", strip=True).strip()
                    if t_text:
                        meta.product_title = t_text

        # 2. Schema.org Product JSON-LD (e.g. ofertas.canaltech.com.br)
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            raw_script = (script.string or script.get_text() or "").strip()
            if not raw_script or '"Product"' not in raw_script:
                continue
            try:
                data = json.loads(raw_script)
            except Exception:
                continue
            if not isinstance(data, dict) or data.get("@type") != "Product":
                continue

            name = str(data.get("name") or "").strip()
            if name:
                clean_name = re.sub(r"^(?:PARCELADO|À VISTA|A VISTA|CUPOM|PIX)\s*\|\s*", "", name, flags=re.I)
                clean_name = re.sub(r"\s*\|\s*(?:À VISTA|A VISTA|PARCELADO|PIX).*$", "", clean_name, flags=re.I)
                if clean_name:
                    meta.product_title = clean_name.strip()

            img = data.get("image")
            if isinstance(img, str) and img.startswith(("http://", "https://")):
                meta.image_url = img

            offers_node = data.get("offers")
            if isinstance(offers_node, dict):
                low_p = parse_price_value(offers_node.get("lowPrice") or offers_node.get("price"))
                if low_p and low_p > 0 and meta.price is None:
                    meta.price = low_p

    # 3. Check Next.js hydrated card price on ofertas.canaltech.com.br if JSON-LD had empty offers
    if meta.price is None and raw_html:
        m = _NEXT_CARD_PRICE_RE.search(raw_html)
        if m:
            raw_p, eyebrow = m.group(1), m.group(2).strip().lower()
            parsed_p = parse_price_value(raw_p)
            if parsed_p and parsed_p > 0:
                inst_match = re.match(r"^(\d{1,2})\s*x\b", eyebrow)
                if inst_match:
                    # e.g. eyebrow="7x de", price="R$ 53,90" -> total price = 7 * 53.90 = 377.30
                    meta.price = round(parsed_p * int(inst_match.group(1)), 2)
                else:
                    meta.price = parsed_p

    return meta

# Intermediate deal-page hosts that render an HTML page containing the real "Ir para a loja" CTA
_INTERMEDIATE_DEAL_HOSTS: tuple[str, ...] = (
    "ofertas.canaltech.com.br",
    "achados.tecnoblog.net",
)

# Hints that an anchor inside an aggregator/news article is an outbound deal CTA redirector
_CTA_HOST_HINTS: tuple[str, ...] = _DIRECT_REDIRECTOR_HOSTS + _INTERMEDIATE_DEAL_HOSTS

# Navigation / non-offer paths on aggregator domains that should never be treated as product CTAs
_IGNORED_AGGREGATOR_PATHS: tuple[str, ...] = (
    "/categorias",
    "/categoria",
    "/cupom-de-desconto",
    "/cupons",
    "/grupos-de-oferta",
    "/grupos",
    "/lojas",
    "/loja",
    "/marcas",
    "/marca",
    "/busca",
    "/search",
    "/sobre",
    "/contato",
    "/privacidade",
    "/programa-de-integridade",
    "/perguntas-frequentes",
    "/termos",
)

# Institutional / non-product paths on allowed stores (e.g. Amazon Prime banners in footers)
_NON_PRODUCT_AMAZON_PREFIXES: tuple[str, ...] = (
    "/prime",
    "/associadosprime",
    "/megaofertaprime",
    "/primeday",
    "/blackfriday",
    "/gp/prime",
    "/gp/help",
    "/gp/css",
    "/gp/video",
    "/gp/goldbox",
    "/gp/bestsellers",
    "/gp/browse",
    "/ap/",
    "/hz/",
    "/music",
    "/audible",
    "/kindle-dbs",
    "/s",
    "/b",
    "/deals",
    "/ofertas",
)

_AMAZON_PRODUCT_ID_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([A-Z0-9]{10})(?:[/?#]|$)",
    re.IGNORECASE,
)

_ML_PRODUCT_ID_RE = re.compile(
    r"(?:/p/MLBU?\d+|/up/MLBU?\d+|\bMLB-?\d{6,})",
    re.IGNORECASE,
)

_NON_PRODUCT_ML_PREFIXES: tuple[str, ...] = (
    "/afiliados",
    "/assinaturas",
    "/meli-mais",
    "/ajuda",
    "/ayuda",
    "/navigation",
    "/gz/",
    "/ofertas",
    "/c/",
    "/importados",
)

_CTA_TEXT_HINTS: tuple[str, ...] = (
    "ir para a loja",
    "pegar oferta",
    "comprar",
    "compre ",
    "ver oferta",
    "aproveitar",
    "aproveite",
    "garanta",
    "confira",
    "amazon",
    "mercado livre",
    "mercadolivre",
    "oferta",
)

_CTA_PATH_HINTS: tuple[str, ...] = (
    "/ofertas/",
    "/go/",
    "/ir/",
    "/out/",
    "/redirect",
    "/click",
    "/produto/",
    "/op2/",
)

_SKIPPED_PARENT_TAGS: frozenset[str] = frozenset({"header", "nav", "footer", "aside"})

_HTTP_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})


def _host_matches(host: str, target: str) -> bool:
    h = host.lower().rstrip(".")
    t = target.lower().lstrip(".")
    return bool(h and t) and (h == t or h.endswith(f".{t}"))


def _is_intermediate_deal_page(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if not any(_host_matches(host, d) for d in _INTERMEDIATE_DEAL_HOSTS):
        return False
    path = (parts.path or "").strip("/")
    if not path:
        return False
    lower_path = f"/{path.lower()}"
    return not any(
        lower_path == ignored or lower_path.startswith(f"{ignored}/")
        for ignored in _IGNORED_AGGREGATOR_PATHS
    )


def _is_ignored_aggregator_nav_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if not any(_host_matches(host, d) for d in _INTERMEDIATE_DEAL_HOSTS):
        return False
    path = (parts.path or "").strip("/")
    if not path:
        return True
    lower_path = f"/{path.lower()}"
    return any(
        lower_path == ignored or lower_path.startswith(f"{ignored}/")
        for ignored in _IGNORED_AGGREGATOR_PATHS
    )


def is_valid_store_product_url(url: str) -> bool:
    """Reject homepages and institutional/subscription pages (e.g. /prime, /associadosprime, /afiliados)."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False

    host = (parts.hostname or "").lower()
    path = (parts.path or "").strip()
    if not path or path == "/":
        return False

    lower_path = path.lower().rstrip("/") or "/"

    if _host_matches(host, "amazon.com.br"):
        for prefix in _NON_PRODUCT_AMAZON_PREFIXES:
            norm = prefix.rstrip("/")
            if lower_path == norm or lower_path.startswith(f"{norm}/"):
                return False
        return bool(_AMAZON_PRODUCT_ID_RE.search(path))

    if _host_matches(host, "mercadolivre.com.br") or _host_matches(host, "mercadolivre.com"):
        for prefix in _NON_PRODUCT_ML_PREFIXES:
            norm = prefix.rstrip("/")
            if lower_path == norm or lower_path.startswith(f"{norm}/"):
                return False
        return bool(_ML_PRODUCT_ID_RE.search(path))

    return True


def unwrap_redirect_param(
    url: str,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
) -> str | None:
    """Extract an embedded allowed store URL from query parameters of a redirector link."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None

    for key, value in parse_qsl(parts.query, keep_blank_values=False):
        if key.lower() not in _REDIRECT_QUERY_KEYS:
            continue
        candidate = unquote(value).strip()
        if (
            candidate.startswith(("http://", "https://"))
            and is_allowed_store_url(candidate, allowed_domains)
            and is_valid_store_product_url(candidate)
        ):
            return candidate
    return None


def _is_inside_chrome(tag: Tag) -> bool:
    """Return True if an anchor sits inside site navigation chrome (<header>, <nav>, <footer>, <aside>)."""
    return any(parent.name in _SKIPPED_PARENT_TAGS for parent in tag.parents)


def _iter_prioritized_anchors(soup: BeautifulSoup) -> list[Tag]:
    """Yield anchors from main article body first, then non-chrome anchors, avoiding header/nav/footer."""
    main_container = soup.find("article") or soup.find("main")
    ordered: list[Tag] = []
    seen_ids: set[int] = set()

    if isinstance(main_container, Tag):
        for anchor in main_container.find_all("a", href=True):
            if _is_inside_chrome(anchor):
                continue
            ordered.append(anchor)
            seen_ids.add(id(anchor))

    for anchor in soup.find_all("a", href=True):
        if id(anchor) in seen_ids or _is_inside_chrome(anchor):
            continue
        ordered.append(anchor)
        seen_ids.add(id(anchor))

    return ordered


def extract_first_allowed_url_from_soup(
    soup: BeautifulSoup | None,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    *,
    page_url: str = "",
) -> str | None:
    """Return the first <a href> in HTML pointing directly (or via redirect param) to an allowed product URL."""
    if soup is None:
        return None

    for anchor in _iter_prioritized_anchors(soup):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        if page_url and not href.startswith(("http://", "https://")):
            href = urljoin(page_url, href)
        if not href.startswith(("http://", "https://")):
            continue

        if is_allowed_store_url(href, allowed_domains) and is_valid_store_product_url(href):
            return href

        unwrapped = unwrap_redirect_param(href, allowed_domains)
        if unwrapped and is_valid_store_product_url(unwrapped):
            return unwrapped

    return None


def extract_candidate_cta_links_from_soup(
    soup: BeautifulSoup | None,
    *,
    page_url: str = "",
    max_candidates: int = 6,
) -> list[str]:
    """Identify up to `max_candidates` outbound CTA/redirector links inside an aggregator article.

    Prioritizes direct redirectors (e.g. canalte.ch, awin1.com) and specific intermediate offer pages
    (e.g. ofertas.canaltech.com.br/<product-slug>/) inside the article body, skipping nav/menu links.
    """
    if soup is None:
        return []

    page_host = (urlsplit(page_url).hostname or "").lower() if page_url else ""
    scored_candidates: list[tuple[int, int, str]] = []
    seen: set[str] = set()

    for idx, anchor in enumerate(_iter_prioritized_anchors(soup)):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        if page_url and not href.startswith(("http://", "https://")):
            href = urljoin(page_url, href)
        if not href.startswith(("http://", "https://")):
            continue
        if href == page_url or href in seen:
            continue
        if _is_ignored_aggregator_nav_url(href):
            continue

        parts = urlsplit(href)
        host = (parts.hostname or "").lower()
        path = (parts.path or "").lower()
        text = anchor.get_text(" ", strip=True).lower()
        rel_tokens = {r.lower() for r in (anchor.get("rel") or [])}

        is_direct_redirector = any(_host_matches(host, h) for h in _DIRECT_REDIRECTOR_HOSTS)
        is_intermediate_offer = _is_intermediate_deal_page(href)
        is_sponsored = "sponsored" in rel_tokens
        has_cta_text = any(hint in text for hint in _CTA_TEXT_HINTS)
        has_cta_path = any(hint in path for hint in _CTA_PATH_HINTS)
        is_external = bool(page_host) and host != page_host

        if not (
            is_direct_redirector
            or is_intermediate_offer
            or is_sponsored
            or (has_cta_text and (is_external or has_cta_path))
        ):
            continue

        # Higher priority = tried first
        priority = 0
        if is_direct_redirector:
            priority += 40
        if is_intermediate_offer:
            priority += 30
        if "ir para a loja" in text or "pegar oferta" in text:
            priority += 25
        elif has_cta_text:
            priority += 10
        if is_sponsored:
            priority += 5

        scored_candidates.append((priority, -idx, href))
        seen.add(href)

    scored_candidates.sort(reverse=True)
    return [href for _, _, href in scored_candidates[:max_candidates]]


def _extract_redirect_target_from_headers(headers: httpx.Headers) -> str:
    """Extract redirect destination from standard Location header or Refresh header (e.g. '1; URL=https://...')."""
    location = (headers.get("location") or "").strip()
    if location:
        return location
    refresh = (headers.get("refresh") or "").strip()
    if refresh:
        match = _REFRESH_URL_RE.search(refresh)
        if match:
            return match.group(1).strip()
    return ""


async def follow_redirects_to_final_url(
    url: str,
    client: httpx.AsyncClient,
    *,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
    max_hops: int = 8,
) -> str | None:
    """Follow HTTP 3xx or Refresh-header redirects hop-by-hop and stop early once a final allowed store product URL is reached."""
    req_headers = build_realistic_headers(extra_headers=headers)
    current = url

    for _ in range(max_hops):
        # Unwrap embedded redirect parameters (e.g. awin1.com?...&ued=...) before making extra hops
        unwrapped = unwrap_redirect_param(current, allowed_domains)
        if unwrapped and is_final_store_url(unwrapped, allowed_domains):
            return unwrapped

        try:
            async with client.stream(
                "GET",
                current,
                headers=req_headers,
                follow_redirects=False,
                timeout=timeout,
            ) as response:
                redirect_target = _extract_redirect_target_from_headers(response.headers)
                if response.status_code in _HTTP_REDIRECT_STATUSES or redirect_target:
                    if not redirect_target:
                        return current
                    next_url = urljoin(str(response.url), redirect_target)

                    unwrapped_next = unwrap_redirect_param(next_url, allowed_domains)
                    if unwrapped_next and is_final_store_url(unwrapped_next, allowed_domains):
                        return unwrapped_next

                    # Stop immediately once a redirect lands on a final allowed store product URL
                    # (avoids slow/bot-blocked store page downloads on Amazon/ML)
                    if is_final_store_url(next_url, allowed_domains) and is_valid_store_product_url(
                        next_url
                    ):
                        return next_url

                    current = next_url
                    continue

                final_url = str(response.url)
                if response.status_code >= 400 and final_url == current:
                    logger.debug(
                        "Redirect resolution returned error status without redirect",
                        extra={"url": current, "status_code": response.status_code},
                    )
                return final_url
        except Exception as exc:
            logger.debug(
                "Failed to follow redirects for URL",
                extra={"url": current, "error_type": type(exc).__name__, "error": str(exc)},
            )
            return current if current != url else None

    return current


async def finalize_allowed_store_url(
    candidate_url: str,
    client: httpx.AsyncClient,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    *,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
) -> str | None:
    """Follow redirects on a candidate URL and return a clean final URL ONLY if it is an allowed store product."""
    # First check if a redirect parameter already reveals an allowed product URL
    unwrapped = unwrap_redirect_param(candidate_url, allowed_domains)
    target = unwrapped or candidate_url

    # If target is already a direct non-shortener final store product URL, clean & return directly
    if is_final_store_url(target, allowed_domains):
        if not is_valid_store_product_url(target):
            return None
        return clean_url(target)

    # Always follow redirects to expand shorteners (canalte.ch, amzn.to, meli.la, /sec/)
    resolved = await follow_redirects_to_final_url(
        target,
        client,
        allowed_domains=allowed_domains,
        headers=headers,
        timeout=timeout,
    )

    if resolved:
        nested = unwrap_redirect_param(resolved, allowed_domains)
        if nested and is_final_store_url(nested, allowed_domains) and is_valid_store_product_url(nested):
            return clean_url(nested)

        if is_final_store_url(resolved, allowed_domains) and is_valid_store_product_url(resolved):
            return clean_url(resolved)

        if resolved != target:
            logger.debug(
                "Resolved URL is outside allowed store domains or not a product page; discarding",
                extra={"candidate_url": target, "resolved_url": resolved},
            )
            return None

    return None


async def _fetch_and_extract_from_html_page(
    page_url: str,
    client: httpx.AsyncClient,
    allowed_domains: Sequence[str],
    *,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
    depth: int = 0,
    max_depth: int = 2,
    visited: set[str] | None = None,
    deal_metadata: StructuredDealMetadata | None = None,
) -> str | None:
    """Fetch an aggregator article or intermediate deal page and resolve the underlying store product URL."""
    if depth >= max_depth:
        return None
    if not page_url or not page_url.startswith(("http://", "https://")):
        return None
    if is_shortener_url(page_url):
        return None

    seen_pages = visited if visited is not None else set()
    if page_url in seen_pages:
        return None
    seen_pages.add(page_url)

    req_headers = build_realistic_headers(
        extra_headers=headers,
        accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    )
    try:
        article_resp = await client.get(
            page_url,
            headers=req_headers,
            follow_redirects=True,
            timeout=timeout,
        )
        article_resp.raise_for_status()
    except Exception as exc:
        logger.debug(
            "Failed to fetch aggregator page for store link extraction",
            extra={
                "page_url": page_url,
                "depth": depth,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        return None

    final_page_url = str(article_resp.url)
    seen_pages.add(final_page_url)

    if is_final_store_url(final_page_url, allowed_domains) and is_valid_store_product_url(
        final_page_url
    ):
        return clean_url(final_page_url)

    article_soup = BeautifulSoup(article_resp.text, "html.parser")

    if deal_metadata is not None:
        page_meta = extract_structured_deal_metadata(article_soup, article_resp.text)
        if page_meta.expired:
            deal_metadata.expired = True
            return None
        if page_meta.price and page_meta.price > 0:
            deal_metadata.price = page_meta.price
        if page_meta.old_price and page_meta.old_price > 0:
            deal_metadata.old_price = page_meta.old_price
        if page_meta.coupon and not deal_metadata.coupon:
            deal_metadata.coupon = page_meta.coupon
        if page_meta.product_title and not deal_metadata.product_title:
            deal_metadata.product_title = page_meta.product_title
        if page_meta.image_url and not deal_metadata.image_url:
            deal_metadata.image_url = page_meta.image_url

    # 1. Direct/embedded allowed product link inside the page body (excludes /prime, /afiliados, etc.)
    article_candidate = extract_first_allowed_url_from_soup(
        article_soup, allowed_domains, page_url=final_page_url
    )
    if article_candidate:
        resolved = await finalize_allowed_store_url(
            article_candidate,
            client,
            allowed_domains,
            headers=headers,
            timeout=timeout,
        )
        if resolved:
            return resolved

    # 2. Prioritized CTA/redirector links (e.g. canalte.ch/op2/... or ofertas.canaltech.com.br/<slug>/)
    article_cta_links = extract_candidate_cta_links_from_soup(
        article_soup, page_url=final_page_url, max_candidates=6
    )
    on_intermediate_page = _is_intermediate_deal_page(final_page_url)
    for cta_url in article_cta_links:
        if _is_intermediate_deal_page(cta_url):
            # Never hop from one intermediate deal page (ofertas.canaltech.com.br/<product-A>)
            # to another intermediate deal page (related/recommended <product-B> in the sidebar)!
            if on_intermediate_page:
                continue
            # Follow intermediate offer page (e.g. Canaltech article -> ofertas.canaltech.com.br -> canalte.ch -> store)
            nested_resolved = await _fetch_and_extract_from_html_page(
                cta_url,
                client,
                allowed_domains,
                headers=headers,
                timeout=timeout,
                depth=depth + 1,
                max_depth=max_depth,
                visited=seen_pages,
                deal_metadata=deal_metadata,
            )
            if nested_resolved:
                return nested_resolved
            continue

        resolved = await finalize_allowed_store_url(
            cta_url,
            client,
            allowed_domains,
            headers=headers,
            timeout=timeout,
        )
        if resolved:
            return resolved
        # If we are already on a specific product's intermediate deal page and its primary outbound
        # redirector (e.g. canalte.ch/op2/...) pointed to a non-whitelisted store (such as KaBuM! or Magalu),
        # stop immediately so we never fall back to related products on the page.
        if on_intermediate_page:
            return None

    return None


async def extract_and_resolve_store_url(
    entry_url: str,
    client: httpx.AsyncClient,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    *,
    rss_soup: BeautifulSoup | None = None,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
    deal_metadata: StructuredDealMetadata | None = None,
) -> str | None:
    """Resolve a real Amazon BR or Mercado Livre product URL from an RSS snippet, direct link, or article page.

    Resolution order:
    1. First whitelisted product URL found inside the RSS entry HTML (`rss_soup`).
    2. `entry_url` itself if it already belongs to `allowed_domains` (or wraps one in query params).
    3. Outbound CTA/redirector links inside `rss_soup` (including intermediate deal pages).
    4. Fetch the aggregator/news article page at `entry_url` (supporting up to 2 hops for intermediate
       deal pages such as `canaltech.com.br/...` -> `ofertas.canaltech.com.br/<slug>/` -> `canalte.ch/...`).
    5. Follow HTTP redirects to obtain the clean final product URL, discarding institutional/non-product pages.
    6. Return None if no valid final Amazon BR or Mercado Livre product URL is found.
    """
    if deal_metadata is not None and rss_soup is not None:
        rss_meta = extract_structured_deal_metadata(rss_soup)
        if rss_meta.expired:
            deal_metadata.expired = True
            return None
        if rss_meta.price and rss_meta.price > 0:
            deal_metadata.price = rss_meta.price
        if rss_meta.old_price and rss_meta.old_price > 0:
            deal_metadata.old_price = rss_meta.old_price
        if rss_meta.coupon:
            deal_metadata.coupon = rss_meta.coupon
        if rss_meta.product_title:
            deal_metadata.product_title = rss_meta.product_title
        if rss_meta.image_url:
            deal_metadata.image_url = rss_meta.image_url

    # 1. Check RSS HTML snippet for a direct whitelisted product link
    rss_candidate = extract_first_allowed_url_from_soup(
        rss_soup, allowed_domains, page_url=entry_url
    )
    if rss_candidate:
        resolved = await finalize_allowed_store_url(
            rss_candidate,
            client,
            allowed_domains,
            headers=headers,
            timeout=timeout,
        )
        if resolved:
            return resolved

    # 2. Check entry_url itself (direct store URL, shortlink, or wrapped redirect param)
    unwrapped_entry = unwrap_redirect_param(entry_url, allowed_domains)
    if unwrapped_entry or is_allowed_store_url(entry_url, allowed_domains):
        resolved = await finalize_allowed_store_url(
            unwrapped_entry or entry_url,
            client,
            allowed_domains,
            headers=headers,
            timeout=timeout,
        )
        if resolved:
            return resolved

    # 3. Check if RSS HTML has a known aggregator CTA redirect link
    rss_cta_links = extract_candidate_cta_links_from_soup(
        rss_soup, page_url=entry_url, max_candidates=3
    )
    visited: set[str] = set()
    attempted_intermediate_deal = False
    for cta_url in rss_cta_links:
        if _is_intermediate_deal_page(cta_url):
            attempted_intermediate_deal = True
            resolved = await _fetch_and_extract_from_html_page(
                cta_url,
                client,
                allowed_domains,
                headers=headers,
                timeout=timeout,
                depth=0,
                max_depth=2,
                visited=visited,
                deal_metadata=deal_metadata,
            )
            if deal_metadata is not None and deal_metadata.expired:
                return None
        else:
            resolved = await finalize_allowed_store_url(
                cta_url,
                client,
                allowed_domains,
                headers=headers,
                timeout=timeout,
            )
        if resolved:
            return resolved

    # If the RSS entry already pointed to a specific intermediate deal page (e.g. ofertas.canaltech.com.br/<slug>)
    # and that deal resolved to a non-whitelisted store (e.g. KaBuM!, Magalu, Acer), do NOT fetch the news
    # article page to scrape unrelated sidebar/recommended product links.
    if attempted_intermediate_deal:
        return None

    # 4. Fetch aggregator/news article page (with 2-hop support for intermediate deal pages)
    return await _fetch_and_extract_from_html_page(
        entry_url,
        client,
        allowed_domains,
        headers=headers,
        timeout=timeout,
        depth=0,
        max_depth=2,
        visited=visited,
        deal_metadata=deal_metadata,
    )
