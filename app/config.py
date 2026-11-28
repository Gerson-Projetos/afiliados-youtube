from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ALLOWED_STORE_DOMAINS: tuple[str, ...] = (
    "amazon.com.br",
    "amzn.to",
    "mercadolivre.com.br",
    "mercadolivre.com",
    "meli.la",
)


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

    # Storage paths (mapped to HD_STORAGE_PATH in Docker)
    temp_dir: str = "./tmp"
    media_dir: str = "./media"

    # LLM Quality Filter (Ollama or Google Gemini)
    llm_provider: Literal["ollama", "gemini"] = Field(
        default="ollama",
        description="LLM provider for deal quality evaluation: 'ollama' or 'gemini'.",
    )
    ollama_url: str = Field(
        default="http://100.78.192.97:11434",
        description="Ollama server base URL.",
    )
    ollama_model: str = Field(
        default="qwen2.5:7b",
        description="Ollama model name for deal evaluation.",
    )
    ollama_timeout_seconds: float = Field(
        default=60.0,
        ge=5.0,
        description="Timeout in seconds for Ollama API requests.",
    )

    # Google Gemini quality filter (google-genai / fallback)
    gemini_api_key: str = Field(
        default="",
        description="Google Gemini API key used by google-genai SDK.",
    )
    gemini_model: str = "gemini-2.5-flash"
    gemini_timeout_seconds: float = Field(default=60.0, ge=5.0)
    gemini_temperature: float = Field(default=0.1, ge=0.0, le=1.0)
    gemini_concurrency: int = Field(
        default=2,
        ge=1,
        le=10,
        description="Max concurrent Gemini API calls.",
    )
    min_hype_score: int = Field(default=6, ge=1, le=10)

    # Affiliate tags / credentials & strict store whitelist
    allowed_store_domains: str = Field(
        default="amazon.com.br,amzn.to,mercadolivre.com.br,mercadolivre.com,meli.la",
        description="Comma-separated whitelist of allowed store and store-shortener domains.",
    )
    amazon_affiliate_tag: str = ""
    mercadolivre_matt_tool: str = ""
    mercadolivre_matt_word: str = ""
    shopee_affiliate_id: str = ""
    shopee_sub_id: str = ""

    @property
    def allowed_store_domains_tuple(self) -> tuple[str, ...]:
        domains: list[str] = []
        seen: set[str] = set()
        for raw in self.allowed_store_domains.split(","):
            cleaned = raw.strip().lower().lstrip(".")
            if cleaned.startswith("www."):
                cleaned = cleaned[4:]
            if cleaned and cleaned not in seen:
                domains.append(cleaned)
                seen.add(cleaned)
        return tuple(domains)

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
