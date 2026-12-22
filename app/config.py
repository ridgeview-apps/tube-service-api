from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    database_url: str = "sqlite+aiosqlite:///./tube_service.db"
    tfl_api_key: str | None = None
    client_api_keys: list[SecretStr] = Field(default_factory=list)
    poll_interval_seconds: int = Field(default=60, ge=30)
    notification_delivery_batch_size: int = Field(default=100, ge=1)
    notification_delivery_poll_interval_seconds: int = Field(default=30, ge=1)
    apns_team_id: str | None = None
    apns_key_id: str | None = None
    apns_bundle_id: str | None = None
    apns_bundle_ids: dict[str, str] = Field(default_factory=dict)
    apns_private_key: SecretStr | None = None
    apns_use_sandbox: bool = True
    apns_test_push_enabled: bool = False
    database_cleanup_enabled: bool = False
    worker_run_retention_days: int = Field(default=30, ge=1)
    notification_retention_days: int = Field(default=30, ge=1)
    history_cache_today_ttl_seconds: int = Field(default=15, ge=0)
    history_cache_past_ttl_seconds: int = Field(default=3600, ge=0)
    http_debug_logging: bool = False
    http_debug_body_limit: int = Field(default=4096, ge=0)

    @property
    def apns_is_configured(self) -> bool:
        private_key = (
            self.apns_private_key.get_secret_value().strip()
            if self.apns_private_key is not None
            else ""
        )
        has_bundle_id = bool(self.apns_bundle_ids) or bool((self.apns_bundle_id or "").strip())
        return has_bundle_id and all(
            value.strip()
            for value in (
                self.apns_team_id or "",
                self.apns_key_id or "",
                private_key,
            )
        )

    @field_validator("client_api_keys")
    @classmethod
    def validate_client_api_keys(
        cls,
        value: list[SecretStr],
    ) -> list[SecretStr]:
        if any(len(secret.get_secret_value()) < 32 for secret in value):
            raise ValueError("Client API keys must be at least 32 characters")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
