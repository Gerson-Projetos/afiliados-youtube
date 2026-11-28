from __future__ import annotations

import json
import logging
from pathlib import Path

from app.collectors.base import BaseCollector, SourceConfig
from app.collectors.json_api_collector import JsonApiCollector
from app.collectors.rss_collector import RSSCollector
from app.config import Settings

logger = logging.getLogger(__name__)

COLLECTOR_REGISTRY: dict[str, type[BaseCollector]] = {
    "rss": RSSCollector,
    "json_api": JsonApiCollector,
}


def load_sources(settings: Settings) -> list[SourceConfig]:
    """Load enabled sources from sources.json and optional RSS_FEEDS env var."""
    sources: list[SourceConfig] = []
    seen_urls: set[str] = set()

    sources_path: Path = settings.sources_path
    if sources_path.exists():
        try:
            raw_data = json.loads(sources_path.read_text(encoding="utf-8"))
            raw_sources = (
                raw_data.get("sources", []) if isinstance(raw_data, dict) else raw_data
            )
            if isinstance(raw_sources, list):
                for entry in raw_sources:
                    cfg = SourceConfig.model_validate(entry)
                    if cfg.enabled and cfg.url not in seen_urls:
                        sources.append(cfg)
                        seen_urls.add(cfg.url)
        except Exception as exc:
            logger.error(
                "Failed to load sources configuration file",
                extra={"path": str(sources_path), "error": str(exc)},
            )
    else:
        logger.warning(
            "Sources file not found; falling back to RSS_FEEDS environment variable",
            extra={"path": str(sources_path)},
        )

    for idx, feed_url in enumerate(settings.env_rss_feed_urls, start=1):
        if feed_url in seen_urls:
            continue
        sources.append(
            SourceConfig(
                name=f"env_rss_{idx}",
                type="rss",
                url=feed_url,
                enabled=True,
            )
        )
        seen_urls.add(feed_url)

    return sources


def build_collectors(settings: Settings) -> list[BaseCollector]:
    """Instantiate all enabled collectors configured for the service."""
    collectors: list[BaseCollector] = []
    for source in load_sources(settings):
        collector_cls = COLLECTOR_REGISTRY.get(source.type)
        if collector_cls is None:
            logger.warning(
                "Unsupported collector type skipped",
                extra={"source": source.name, "type": source.type},
            )
            continue
        collectors.append(
            collector_cls(
                source=source,
                default_max_items=settings.scrape_max_items_per_source,
                allowed_store_domains=settings.allowed_store_domains_tuple,
            )
        )
    return collectors
