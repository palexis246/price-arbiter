from decimal import Decimal
from functools import lru_cache
from urllib.parse import quote

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model: str = ""
    daily_token_budget: int = 100_000
    llm_timeout_seconds: float = 90.0

    api_key: str = ""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    searxng_url: str = "http://searxng:8080"
    searxng_engines: str = "yahoo,yandex"
    search_provider: str = "auto"
    brave_search_api_key: str = ""
    serper_api_key: str = ""
    serper_shopping: bool = True
    browserless_ws_url: str = "ws://browserless:3000"
    browserless_token: str = ""

    enable_storefront_discovery: bool = True
    storefront_max_domains: int = 20
    enable_shop_catalog_discovery: bool = True
    shop_catalog_url: str = "https://mcp.shop.com/"

    fx_api_url: str = "https://api.frankfurter.dev/v1/latest"
    database_path: str = "data/price_arbiter.db"

    default_postal_code: str = "16121"
    default_country_code: str = "IT"
    default_currency: str = "EUR"

    max_concurrent_scrapes: int = 2
    min_domain_delay_sec: float = 20.0
    max_domain_delay_sec: float = 45.0
    bot_blocked_cooldown_hours: int = 6
    refresh_offer_time_budget_sec: float = 180.0
    max_offers_per_scrape_cycle: int = 24
    respect_robots_txt: bool = True

    scrape_interval_minutes: int = 60
    smart_monitoring_enabled: bool = True
    min_scrape_interval_minutes: int = 30
    max_scrape_interval_minutes: int = 360
    scheduler_tick_minutes: int = 15
    discovery_refresh_hours: int = 72


    min_discount_percent: Decimal = Decimal("15.0")
    min_price_drop_eur: Decimal = Decimal("5.00")
    alert_cooldown_hours: int = 24

    max_pdf_bytes: int = 15 * 1024 * 1024
    max_pdf_pages: int = 80
    max_html_bytes: int = 3 * 1024 * 1024

    enable_scheduler: bool = True
    log_level: str = "INFO"

    @field_validator("default_country_code")
    @classmethod
    def _upper_country(cls, value: str) -> str:
        return value.strip().upper() or "IT"

    @field_validator("default_currency")
    @classmethod
    def _upper_currency(cls, value: str) -> str:
        return value.strip().upper() or "EUR"

    @field_validator("search_provider")
    @classmethod
    def _norm_search_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized in {"auto", "searxng", "brave", "serper", "hybrid"}:
            return normalized
        return "auto"


    @field_validator("max_concurrent_scrapes")
    @classmethod
    def _min_concurrency(cls, value: int) -> int:
        return max(1, value)

    @property
    def browserless_endpoint(self) -> str:
        base = self.browserless_ws_url.rstrip("/")
        if self.browserless_token:
            sep = "&" if "?" in base else "?"
            return f"{base}{sep}token={quote(self.browserless_token, safe='')}"
        return base

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key.strip() and self.llm_model.strip())

    @property
    def active_search_providers(self) -> list[str]:
        mode = self.search_provider
        has_brave = bool(self.brave_search_api_key.strip())
        has_serper = bool(self.serper_api_key.strip())
        if mode == "searxng":
            return ["searxng"]
        if mode == "brave":
            return ["brave"] if has_brave else []
        if mode == "serper":
            return ["serper"] if has_serper else []
        if mode == "hybrid":
            providers = ["searxng"]
            if has_brave:
                providers.append("brave")
            if has_serper:
                providers.append("serper")
            return providers
        # mode == "auto": prefer configured official APIs, fall back to SearXNG.
        providers: list[str] = []
        if has_brave:
            providers.append("brave")
        if has_serper:
            providers.append("serper")
        providers.append("searxng")
        return providers


@lru_cache
def get_settings() -> Settings:
    return Settings()
