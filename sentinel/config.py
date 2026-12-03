"""Configuration settings for OdooSentinel."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class OdooSettings(BaseSettings):
    """Connection and authentication settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    odoo_url: str = Field(default="http://localhost:8069", alias="ODOO_URL")
    odoo_db: str = Field(default="odoodb", alias="ODOO_DB")
    odoo_username: str = Field(default="admin", alias="ODOO_USERNAME")
    odoo_password: str = Field(default="", alias="ODOO_PASSWORD")
    odoo_timeout_seconds: int = Field(default=30, ge=1, le=300, alias="ODOO_TIMEOUT_SECONDS")


def get_odoo_settings() -> OdooSettings:
    """Return a validated OdooSettings instance from the current environment."""
    return OdooSettings()


class StateSettings(BaseSettings):
    """Durable SQLite operational state settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    state_db_path: str = Field(default="data/sentinel_state.db", alias="SENTINEL_STATE_DB_PATH")


def get_state_settings() -> StateSettings:
    """Return a validated StateSettings instance from the current environment."""
    return StateSettings()


class LLMSettings(BaseSettings):
    """Bounded external LLM reasoning settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    llm_enabled: bool = Field(default=False, alias="SENTINEL_LLM_ENABLED")
    llm_provider: str = Field(default="openai_compatible", alias="SENTINEL_LLM_PROVIDER")
    llm_base_url: str = Field(default="http://localhost:11434/v1", alias="SENTINEL_LLM_BASE_URL")
    llm_api_key: str = Field(default="", alias="SENTINEL_LLM_API_KEY")
    llm_model: str = Field(default="llama3.1:8b", alias="SENTINEL_LLM_MODEL")
    llm_timeout_seconds: float = Field(
        default=10.0,
        ge=0.5,
        le=120.0,
        alias="SENTINEL_LLM_TIMEOUT_SECONDS",
    )
    llm_max_retries: int = Field(default=1, ge=0, le=5, alias="SENTINEL_LLM_MAX_RETRIES")
    llm_max_tokens: int = Field(default=350, ge=50, le=2000, alias="SENTINEL_LLM_MAX_TOKENS")
    llm_daily_request_limit: int = Field(
        default=200,
        ge=0,
        le=100000,
        alias="SENTINEL_LLM_DAILY_REQUEST_LIMIT",
    )
    llm_daily_token_limit: int = Field(
        default=100000,
        ge=0,
        le=50000000,
        alias="SENTINEL_LLM_DAILY_TOKEN_LIMIT",
    )


def get_llm_settings() -> LLMSettings:
    """Return a validated LLMSettings instance from the current environment."""
    return LLMSettings()


class ApprovalSettings(BaseSettings):
    """Human approval gateway settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    approval_signing_secret: str = Field(default="", alias="SENTINEL_APPROVAL_SIGNING_SECRET")
    approval_api_token: str = Field(default="", alias="SENTINEL_APPROVAL_API_TOKEN")
    approval_ttl_seconds: int = Field(
        default=3600,
        ge=60,
        le=604800,
        alias="SENTINEL_APPROVAL_TTL_SECONDS",
    )


def get_approval_settings() -> ApprovalSettings:
    """Return a validated ApprovalSettings instance from the current environment."""
    return ApprovalSettings()


class OpsSettings(BaseSettings):
    """Autonomous scheduler and HTTP service settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = Field(default="0.0.0.0", alias="SENTINEL_HOST")
    port: int = Field(default=8080, ge=1, le=65535, alias="SENTINEL_PORT")
    poll_interval_seconds: float = Field(
        default=60.0,
        ge=1.0,
        le=86400.0,
        alias="SENTINEL_POLL_INTERVAL_SECONDS",
    )
    log_level: str = Field(default="INFO", alias="SENTINEL_LOG_LEVEL")


def get_ops_settings() -> OpsSettings:
    """Return a validated OpsSettings instance from the current environment."""
    return OpsSettings()
