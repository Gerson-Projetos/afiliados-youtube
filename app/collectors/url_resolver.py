from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from app.collectors.base import build_realistic_headers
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

# Hints that an anchor inside an aggregator/news article is an outbound deal CTA redirector
_CTA_HOST_HINTS: tuple[str, ...] = (
    "ofertas.canaltech.com.br",
    "achados.tecnoblog.net",
    "awin1.com",
    "lomadee.com",
    "redir.lomadee.com",
    "bit.ly",
    "tidd.ly",
    "cutt.ly",
    "tinyurl.com",
    "encurtador.com.br",
)

_CTA_TEXT_HINTS: tuple[str, ...] = (
    "amazon",
    "mercado livre",
    "mercadolivre",
    "comprar",
    "ver oferta",
    "aproveitar",
    "ir para a loja",
    "confira",
    "garanta",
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
)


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
        if candidate.startswith(("http://", "https://")) and is_allowed_store_url(
            candidate, allowed_domains
        ):
            return candidate
    return None


def _is_non_homepage_url(url: str) -> bool:
    """Reject bare store homepages (e.g. https://www.amazon.com.br/) when scanning articles."""
    parts = urlsplit(url)
    path = (parts.path or "").strip("/")
    return bool(path or parts.query)


def extract_first_allowed_url_from_soup(
    soup: BeautifulSoup | None,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    *,
    page_url: str = "",
) -> str | None:
    """Return the first <a href> in HTML pointing directly (or via redirect param) to allowed_domains."""
    if soup is None:
        return None

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        if page_url and not href.startswith(("http://", "https://")):
            href = urljoin(page_url, href)
        if not href.startswith(("http://", "https://")):
            continue

        if is_allowed_store_url(href, allowed_domains) and _is_non_homepage_url(href):
            return href

        unwrapped = unwrap_redirect_param(href, allowed_domains)
        if unwrapped and _is_non_homepage_url(unwrapped):
            return unwrapped

    return None


def extract_candidate_cta_links_from_soup(
    soup: BeautifulSoup | None,
    *,
    page_url: str = "",
    max_candidates: int = 3,
) -> list[str]:
    """Identify up to `max_candidates` outbound CTA/redirector links inside an aggregator article."""
    if soup is None:
        return []

    page_host = (urlsplit(page_url).hostname or "").lower() if page_url else ""
    candidates: list[str] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        if page_url and not href.startswith(("http://", "https://")):
            href = urljoin(page_url, href)
        if not href.startswith(("http://", "https://")):
            continue
        if href == page_url or href in seen:
            continue

        parts = urlsplit(href)
        host = (parts.hostname or "").lower()
        path = (parts.path or "").lower()
        text = anchor.get_text(" ", strip=True).lower()
        rel_tokens = {r.lower() for r in (anchor.get("rel") or [])}

        is_known_cta_host = any(host == h or host.endswith(f".{h}") for h in _CTA_HOST_HINTS)
        is_sponsored = "sponsored" in rel_tokens
        has_cta_text = any(hint in text for hint in _CTA_TEXT_HINTS)
        has_cta_path = any(hint in path for hint in _CTA_PATH_HINTS)
        is_external = bool(page_host) and host != page_host

        if is_known_cta_host or is_sponsored or (has_cta_text and (is_external or has_cta_path)):
            candidates.append(href)
            seen.add(href)
            if len(candidates) >= max_candidates:
                break

    return candidates


async def follow_redirects_to_final_url(
    url: str,
    client: httpx.AsyncClient,
    *,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
) -> str | None:
    """Follow HTTP redirects (follow_redirects=True) without downloading large HTML bodies."""
    req_headers = build_realistic_headers(extra_headers=headers)
    try:
        async with client.stream(
            "GET",
            url,
            headers=req_headers,
            follow_redirects=True,
            timeout=timeout,
        ) as response:
            final_url = str(response.url)
            if response.status_code >= 400 and final_url == url:
                logger.debug(
                    "Redirect resolution returned error status without redirect",
                    extra={"url": url, "status_code": response.status_code},
                )
            return final_url
    except Exception as exc:
        logger.debug(
            "Failed to follow redirects for URL",
            extra={"url": url, "error_type": type(exc).__name__, "error": str(exc)},
        )
        return None


async def finalize_allowed_store_url(
    candidate_url: str,
    client: httpx.AsyncClient,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    *,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
) -> str | None:
    """Follow redirects on a candidate URL and return a clean final URL ONLY if it is an allowed store."""
    # First check if a redirect parameter already reveals an allowed URL
    unwrapped = unwrap_redirect_param(candidate_url, allowed_domains)
    target = unwrapped or candidate_url

    # Always follow redirects to expand shorteners (amzn.to, meli.la, /sec/) and confirm final host
    resolved = await follow_redirects_to_final_url(
        target,
        client,
        headers=headers,
        timeout=timeout,
    )

    if resolved:
        # Handle chained redirect query parameter if final URL still wraps an allowed URL
        nested = unwrap_redirect_param(resolved, allowed_domains)
        if nested and is_final_store_url(nested, allowed_domains):
            return clean_url(nested)

        if is_final_store_url(resolved, allowed_domains):
            return clean_url(resolved)

        # If redirect landed on a disallowed domain (e.g. blog or other retailer), discard!
        if resolved != target:
            logger.debug(
                "Resolved URL is outside allowed store domains; discarding",
                extra={"candidate_url": target, "resolved_url": resolved},
            )
            return None

    # Fallback ONLY when target is ALREADY a direct non-shortener final store URL
    # (e.g. Amazon/ML returned a transient network/bot error during redirect probe).
    if is_final_store_url(target, allowed_domains):
        return clean_url(target)

    return None


async def extract_and_resolve_store_url(
    entry_url: str,
    client: httpx.AsyncClient,
    allowed_domains: Sequence[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
    *,
    rss_soup: BeautifulSoup | None = None,
    headers: dict[str, str] | None = None,
    timeout: Any = httpx.USE_CLIENT_DEFAULT,
) -> str | None:
    """Resolve a real Amazon BR or Mercado Livre URL from an RSS snippet, direct link, or article page.

    Resolution order:
    1. First whitelisted URL found inside the RSS entry HTML (`rss_soup`).
    2. `entry_url` itself if it already belongs to `allowed_domains` (or wraps one in query params).
    3. Fetch the aggregator/news article page at `entry_url` (`follow_redirects=True`):
       - If the page itself redirects onto an allowed store domain, use it.
       - Otherwise parse the article HTML and pick the first link matching `allowed_domains`.
       - As a final fallback, follow up to 3 outbound CTA/redirector links (e.g. ofertas.canaltech.com.br)
         and accept the first one whose final destination lands on an allowed final store domain.
    4. Always follow redirects (`follow_redirects=True`) on the extracted link to obtain the clean final URL.
    5. Return None if no valid final Amazon BR or Mercado Livre URL is found.
    """
    # 1. Check RSS HTML snippet for a direct whitelisted link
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

    # 3. Check if RSS HTML has a known aggregator CTA redirect link (e.g. ofertas.canaltech.com.br)
    rss_cta_links = extract_candidate_cta_links_from_soup(
        rss_soup, page_url=entry_url, max_candidates=2
    )
    for cta_url in rss_cta_links:
        resolved = await finalize_allowed_store_url(
            cta_url,
            client,
            allowed_domains,
            headers=headers,
            timeout=timeout,
        )
        if resolved:
            return resolved

    # 4. Fetch aggregator/news article page to extract the real store link
    if not entry_url or not entry_url.startswith(("http://", "https://")):
        return None
    if is_shortener_url(entry_url):
        return None

    req_headers = build_realistic_headers(
        extra_headers=headers,
        accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    )
    try:
        article_resp = await client.get(
            entry_url,
            headers=req_headers,
            follow_redirects=True,
            timeout=timeout,
        )
        article_resp.raise_for_status()
    except Exception as exc:
        logger.debug(
            "Failed to fetch aggregator article page for store link extraction",
            extra={"entry_url": entry_url, "error_type": type(exc).__name__, "error": str(exc)},
        )
        return None

    final_page_url = str(article_resp.url)
    if is_final_store_url(final_page_url, allowed_domains):
        return clean_url(final_page_url)

    article_soup = BeautifulSoup(article_resp.text, "html.parser")

    # 4a. First direct/embedded allowed link inside the article HTML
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

    # 4b. Fallback: follow up to 3 CTA/redirector links on the article page
    article_cta_links = extract_candidate_cta_links_from_soup(
        article_soup, page_url=final_page_url, max_candidates=3
    )
    for cta_url in article_cta_links:
        resolved = await finalize_allowed_store_url(
            cta_url,
            client,
            allowed_domains,
            headers=headers,
            timeout=timeout,
        )
        if resolved:
            return resolved

    return None
