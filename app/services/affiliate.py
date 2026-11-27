from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.config import Settings

logger = logging.getLogger(__name__)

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
    r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([A-Z0-9]{10})(?:[/?]|$)",
    re.IGNORECASE,
)
_AMAZON_REF_PATH_RE = re.compile(r"/ref=[^/?#]*", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")


def _is_stripped_param(param_name: str) -> bool:
    lowered = param_name.lower()
    return (
        lowered.startswith("utm_")
        or lowered.startswith("matt_")
        or lowered in STRIPPED_QUERY_PARAMS
    )


def _matches_domain(hostname: str, domain: str) -> bool:
    host = hostname.lower()
    return host == domain or host.endswith(f".{domain}")


def clean_url(url: str) -> str:
    """Strip third-party tracking/affiliate parameters and canonicalize known retail paths."""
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
    """Cleans third-party tracking params and converts supported URLs into affiliate links."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def convert(self, original_url: str) -> str:
        """Clean URL and inject the appropriate affiliate tag based on merchant domain."""
        cleaned = clean_url(original_url)
        if not cleaned:
            return original_url

        hostname = (urlsplit(cleaned).hostname or "").lower()

        if _matches_domain(hostname, "amazon.com.br"):
            return self.convert_amazon(cleaned)

        if _matches_domain(hostname, "mercadolivre.com.br") or _matches_domain(
            hostname, "mercadolivre.com"
        ):
            return self.convert_mercadolivre(cleaned)

        if _matches_domain(hostname, "shopee.com.br"):
            return self.convert_shopee(cleaned)

        return cleaned

    def convert_amazon(self, cleaned_url: str) -> str:
        """Inject ?tag={AMAZON_AFFILIATE_TAG} into cleaned amazon.com.br URLs."""
        tag = self.settings.amazon_affiliate_tag.strip()
        if not tag:
            logger.debug(
                "AMAZON_AFFILIATE_TAG is empty; returning clean Amazon URL without tag"
            )
            return cleaned_url

        parts = urlsplit(cleaned_url)
        query_items = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if k.lower() != "tag"
        ]
        query_items.append(("tag", tag))
        new_query = urlencode(query_items, doseq=True)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))

    def convert_mercadolivre(self, cleaned_url: str) -> str:
        """Placeholder for Mercado Livre affiliate link conversion.

        Como integrar futuramente:
        1. Via parâmetros oficiais do Programa de Afiliados do Mercado Livre:
           - Preencha `MERCADOLIVRE_MATT_TOOL` e `MERCADOLIVRE_MATT_WORD` no `.env`.
           - Injete `?matt_tool=<id>&matt_word=<tag>` ou chame o endpoint oficial de
             geração de links curtos (`/affiliate-program/api/v2/stripe/user/links`).
        2. Caso utilize links encurtados (`meli.la`), faça a troca assíncrona aqui
           armazenando o token/cookie de sessão em um secret seguro.
        """
        matt_tool = self.settings.mercadolivre_matt_tool.strip()
        matt_word = self.settings.mercadolivre_matt_word.strip()

        if matt_tool and matt_word:
            parts = urlsplit(cleaned_url)
            query_items = parse_qsl(parts.query, keep_blank_values=False)
            query_items.extend([("matt_tool", matt_tool), ("matt_word", matt_word)])
            return urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(query_items, doseq=True), "")
            )

        logger.debug(
            "Mercado Livre affiliate converter placeholder invoked; returning cleaned URL"
        )
        return cleaned_url

    def convert_shopee(self, cleaned_url: str) -> str:
        """Placeholder for Shopee Brasil affiliate link conversion.

        Como integrar futuramente:
        1. Via Shopee Open Platform Affiliate GraphQL API (`generateShortLink`):
           - Gere assinatura SHA-256 usando `AppId`, `Timestamp`, `Payload` e `Secret`.
           - Envie mutation `generateShortLink(input: {originUrl, subIds})` e retorne `shortLink`.
        2. Alternativamente, monte a Universal Link de afiliado configurando
           `SHOPEE_AFFILIATE_ID` e `SHOPEE_SUB_ID` no `.env`.
        """
        logger.debug(
            "Shopee affiliate converter placeholder invoked; returning cleaned URL",
            extra={
                "has_affiliate_id": bool(self.settings.shopee_affiliate_id.strip()),
            },
        )
        return cleaned_url
