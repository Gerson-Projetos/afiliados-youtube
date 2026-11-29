from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from collections.abc import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.config import DEFAULT_ALLOWED_STORE_DOMAINS, Settings

logger = logging.getLogger(__name__)

# Shortener domains that are allowed as candidate links in feeds/articles
# but MUST be resolved via HTTP redirects to a real final store URL before monetization.
SHORTENER_DOMAINS: frozenset[str] = frozenset({"amzn.to", "meli.la"})

_SHORTENER_PATH_PREFIXES: tuple[str, ...] = (
    "/sec/",
    "/gp/r.html",
    "/exec/obidos/redirect",
)

# Tracking and third-party affiliate query parameters stripped from every URL
STRIPPED_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        # General marketing / analytics
        "fbclid",
        "gclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "si",
        "spm",
        "source",
        "src",
        "campaign",
        "aff",
        "aff_id",
        "affiliate",
        "affiliate_id",
        "partner",
        "partner_id",
        "tracking_id",
        "sub_id",
        "subid",
        "clickid",
        "click_id",
        # Amazon tracking & third-party affiliate tags
        "tag",
        "linkcode",
        "linkid",
        "camp",
        "creative",
        "creativeasin",
        "ascsubtag",
        "asc_contentid",
        "asc_campaign",
        "ref",
        "ref_",
        "pd_rd_r",
        "pd_rd_w",
        "pd_rd_wg",
        "pf_rd_i",
        "pf_rd_m",
        "pf_rd_p",
        "pf_rd_r",
        "pf_rd_s",
        "pf_rd_t",
        "qid",
        "sr",
        "keywords",
        "dib",
        "dib_tag",
        "sprefix",
        "crid",
        "th",
        "psc",
        "ie",
        "encoding",
        "_encoding",
        "smid",
        # Mercado Livre tracking / affiliate params
        "matt_tool",
        "matt_word",
        "matt_source",
        "matt_campaign_id",
        "matt_ad_group_id",
        "matt_match_type",
        "matt_network",
        "matt_device",
        "matt_creative",
        "matt_keyword",
        "matt_ad_position",
        "matt_ad_type",
        "matt_merchant_id",
        "matt_product_id",
        "matt_product_partition_id",
        "matt_target_id",
        "pdp_filters",
        "search_layout",
        "polycard_client",
        "wid",
        "sid",
        "is_advertising",
        "backend_model",
        "searchvariation",
        "deal_print_id",
        "promotion_type",
        "c_id",
        "c_uid",
        "reco_item_pos",
        "reco_backend",
        "reco_backend_type",
        "reco_client",
        "reco_id",
        "origin",
        "quantity",
        # Shopee tracking / affiliate params
        "af_siteid",
        "af_sub_siteid",
        "pid",
        "c",
        "utm_content",
        "sp_atk",
        "xptdk",
    }
)

_AMAZON_ASIN_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([A-Z0-9]{10})(?:[/?#]|$)",
    re.IGNORECASE,
)
_ML_PRODUCT_ID_RE = re.compile(
    r"(?:/p/MLBU?\d+|/up/MLBU?\d+|\bMLB-?\d{6,})",
    re.IGNORECASE,
)
_AMAZON_REF_PATH_RE = re.compile(r"/ref=[^/?#]*", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")


class DisallowedStoreURLError(ValueError):
    """Raised when a URL does not belong to an allowed final store domain."""


def _is_stripped_param(param_name: str) -> bool:
    lowered = param_name.lower()
    return (
        lowered.startswith("utm_")
        or lowered.startswith("matt_")
        or lowered.startswith("pd_rd_")
        or lowered.startswith("pf_rd_")
        or lowered.startswith("reco_")
        or lowered in STRIPPED_QUERY_PARAMS
    )


def _matches_domain(hostname: str, domain: str) -> bool:
    host = hostname.lower().rstrip(".")
    target = domain.lower().lstrip(".")
    if target.startswith("www."):
        target = target[4:]
    return bool(host and target) and (host == target or host.endswith(f".{target}"))


def is_allowed_store_url(
    url: str,
    allowed_domains: Iterable[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
) -> bool:
    """Return True if URL uses http(s) and its hostname matches any domain in allowed_domains."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"}:
        return False
    hostname = (parts.hostname or "").lower()
    if not hostname:
        return False
    return any(_matches_domain(hostname, domain) for domain in allowed_domains)


def is_shortener_url(url: str) -> bool:
    """Return True if URL is a known store shortener/redirect path that must be expanded."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    hostname = (parts.hostname or "").lower()
    if any(_matches_domain(hostname, d) for d in SHORTENER_DOMAINS):
        return True
    path = (parts.path or "").lower()
    if any(path.startswith(prefix) for prefix in _SHORTENER_PATH_PREFIXES):
        return True
    return False


def is_final_store_url(
    url: str,
    allowed_domains: Iterable[str] = DEFAULT_ALLOWED_STORE_DOMAINS,
) -> bool:
    """Return True only for resolved, non-shortener store product URLs in the allowed whitelist."""
    if not is_allowed_store_url(url, allowed_domains) or is_shortener_url(url):
        return False
    parts = urlsplit(url.strip())
    hostname = (parts.hostname or "").lower()
    path = parts.path or ""
    if _matches_domain(hostname, "amazon.com.br"):
        return bool(_AMAZON_ASIN_RE.search(path))
    if _matches_domain(hostname, "mercadolivre.com.br") or _matches_domain(
        hostname, "mercadolivre.com"
    ):
        return bool(_ML_PRODUCT_ID_RE.search(path))
    return True


def clean_url(url: str) -> str:
    """Strip third-party tracking/affiliate parameters and canonicalize Amazon/ML paths."""
    raw = url.strip()
    if not raw:
        return ""

    parts = urlsplit(raw)
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    path = parts.path or ""

    # Canonicalize Amazon product URLs to /dp/<ASIN> for clean deduplication & affiliate links
    hostname = (parts.hostname or "").lower()
    if _matches_domain(hostname, "amazon.com.br"):
        asin_match = _AMAZON_ASIN_RE.search(path)
        if asin_match:
            asin = asin_match.group(1).upper()
            path = f"/dp/{asin}"
        else:
            path = _AMAZON_REF_PATH_RE.sub("", path)

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not _is_stripped_param(k)
    ]
    # Sort query parameters deterministically so identical URLs produce identical hashes
    filtered_query.sort(key=lambda item: (item[0].lower(), item[1]))
    clean_query = urlencode(filtered_query, doseq=True)

    # Drop fragments (#...) which are client-side only
    return urlunsplit((scheme, netloc, path.rstrip("/") or "/", clean_query, ""))


def normalize_title(title: str) -> str:
    """Normalize offer title (ASCII lowercase, single spaces) for fallback hashing."""
    normalized = unicodedata.normalize("NFKD", title)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
    alnum = _NON_ALNUM_RE.sub(" ", ascii_only)
    return _WHITESPACE_RE.sub(" ", alnum).strip()


def generate_external_hash(original_url: str, title: str) -> str:
    """Generate a deterministic SHA-256 hash from the cleaned URL (or normalized title)."""
    cleaned = clean_url(original_url)
    basis = cleaned if cleaned else f"title:{normalize_title(title)}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


class AffiliateConverter:
    """Strictly validates allowed store domains (Amazon BR & Mercado Livre) and converts affiliate links."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        return self.settings.allowed_store_domains_tuple

    def is_allowed_candidate(self, url: str) -> bool:
        """Return True if URL matches any domain in ALLOWED_STORE_DOMAINS (including shorteners)."""
        return is_allowed_store_url(url, self.allowed_domains)

    def is_allowed_final_url(self, url: str) -> bool:
        """Return True if URL is a resolved final store URL (never a blog/news site or shortener)."""
        return is_final_store_url(url, self.allowed_domains)

    def convert(self, original_url: str) -> str:
        """Clean URL and convert into an affiliate link ONLY for Amazon BR and Mercado Livre.

        Raises DisallowedStoreURLError if the URL does not point to an allowed final store
        domain, guaranteeing that blog/news URLs or third-party shortlinks are never saved
        as affiliate_url.
        """
        cleaned = clean_url(original_url)
        if not cleaned or not self.is_allowed_final_url(cleaned):
            raise DisallowedStoreURLError(
                f"URL is not an allowed final store URL (Amazon BR / Mercado Livre): {original_url!r}"
            )

        hostname = (urlsplit(cleaned).hostname or "").lower()

        if _matches_domain(hostname, "amazon.com.br"):
            return self.convert_amazon(cleaned)

        if _matches_domain(hostname, "mercadolivre.com.br") or _matches_domain(
            hostname, "mercadolivre.com"
        ):
            return self.convert_mercadolivre(cleaned)

        raise DisallowedStoreURLError(
            f"Unsupported store domain for affiliate conversion: {hostname!r}"
        )

    def convert_amazon(self, cleaned_url: str) -> str:
        """Clean old tracking params, preserve /dp/<ASIN>, and inject ?tag={AMAZON_AFFILIATE_TAG}."""
        normalized = clean_url(cleaned_url)
        tag = self.settings.amazon_affiliate_tag.strip()
        if not tag:
            logger.debug(
                "AMAZON_AFFILIATE_TAG is empty; returning clean Amazon URL without tag"
            )
            return normalized

        parts = urlsplit(normalized)
        query_items = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if k.lower() != "tag"
        ]
        query_items.append(("tag", tag))
        new_query = urlencode(query_items, doseq=True)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))

    def convert_mercadolivre(self, cleaned_url: str) -> str:
        """Keep clean Mercado Livre product URL or inject configured matt_tool / matt_word params."""
        normalized = clean_url(cleaned_url)
        matt_tool = self.settings.mercadolivre_matt_tool.strip()
        matt_word = self.settings.mercadolivre_matt_word.strip()

        if matt_tool and matt_word:
            parts = urlsplit(normalized)
            query_items = [
                (k, v)
                for k, v in parse_qsl(parts.query, keep_blank_values=False)
                if k.lower() not in {"matt_tool", "matt_word"}
            ]
            query_items.extend([("matt_tool", matt_tool), ("matt_word", matt_word)])
            return urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(query_items, doseq=True), "")
            )

        logger.debug(
            "Returning clean Mercado Livre product URL (no matt_tool/matt_word configured)"
        )
        return normalized
