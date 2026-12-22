from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_secret: str = "dev-secret-not-for-production"
    database_url: str = "sqlite:///./litekiz.db"
    code_price: float = 0.61

    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    db_wait_seconds: int = 30

    demo_seed_on_start: bool = False

    wb_content_url: str = "https://content-api.wildberries.ru"
    wb_analytics_url: str = "https://seller-analytics-api.wildberries.ru"
    ozon_url: str = "https://api-seller.ozon.ru"
    gismt_url: str = "https://markirovka.crpt.ru"
    gismt_product_groups: str = "lp,shoes"
    collect_returns_days: int = 30
    collect_timeout_seconds: float = 30.0
    collect_max_retries: int = 5
    collect_interval_scale: float = 1.0
    wb_stock_poll_seconds: float = 5.0
    wb_stock_poll_attempts: int = 60

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def gismt_product_groups_list(self) -> list[str]:
        return [group.strip() for group in self.gismt_product_groups.split(",") if group.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
