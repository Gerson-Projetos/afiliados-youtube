from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.affiliate import (
    AffiliateConverter,
    DisallowedStoreURLError,
    clean_url,
    generate_external_hash,
    is_allowed_store_url,
    is_final_store_url,
)

if TYPE_CHECKING:
    from app.services.gemini_filter import GeminiFilterService

__all__ = [
    "AffiliateConverter",
    "DisallowedStoreURLError",
    "GeminiFilterService",
    "clean_url",
    "generate_external_hash",
    "is_allowed_store_url",
    "is_final_store_url",
]


def __getattr__(name: str):
    if name == "GeminiFilterService":
        from app.services.gemini_filter import GeminiFilterService

        return GeminiFilterService
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")

