from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "BR Tech Deals Affiliate API"
    app_version: str = "1.0.0"
    environment: Literal["development", "staging", "production"] = "production"
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # Security
    api_key: str = Field(
        default="change-me-in-production",
        description="Static API key required in the X-API-Key header.",
    )

    # Database (SQLite with WAL mode)
    database_url: str = "sqlite:///./data/deals.db"

    # Deduplication & pricing rules
    dedup_window_hours: int = Field(default=72, ge=1)
    min_price_drop_percent: float = Field(default=5.0, ge=0.0, le=100.0)

    # Collectors & HTTP client
    sources_file: str = "sources.json"
    rss_feeds: str = Field(
        default="",
        description="Optional comma-separated list of additional RSS feed URLs.",
    )
    http_timeout_seconds: float = Field(default=20.0, ge=1.0)
    http_max_redirects: int = Field(default=5, ge=0)
    scrape_max_items_per_source: int = Field(default=30, ge=1, le=200)

    # Ollama quality filter
    ollama_base_url: str = "http://ollama:11434"
    ollama_model: str = "qwen2.5:7b"
    ollama_timeout_seconds: float = Field(default=120.0, ge=5.0)
    ollama_temperature: float = Field(default=0.1, ge=0.0, le=1.0)
    ollama_concurrency: int = Field(
        default=1,
        ge=1,
        le=4,
        description="Max concurrent Ollama calls (keep 1 on CPU-only VPS).",
    )
    min_hype_score: int = Field(default=6, ge=1, le=10)

    # Affiliate tags / credentials
    amazon_affiliate_tag: str = ""
    mercadolivre_matt_tool: str = ""
    mercadolivre_matt_word: str = ""
    shopee_affiliate_id: str = ""
    shopee_sub_id: str = ""

    @property
    def ollama_generate_url(self) -> str:
        return f"{self.ollama_base_url.rstrip('/')}/api/generate"

    @property
    def ollama_tags_url(self) -> str:
        return f"{self.ollama_base_url.rstrip('/')}/api/tags"

    @property
    def env_rss_feed_urls(self) -> list[str]:
        if not self.rss_feeds.strip():
            return []
        return [u.strip() for u in self.rss_feeds.split(",") if u.strip()]

    @property
    def sources_path(self) -> Path:
        return Path(self.sources_file)


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
