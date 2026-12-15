from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import APP_VERSION

DEMO_WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
DEMO_WORKSPACE_NAME = "CS701 · Operating Systems & Algorithms (Demo)"
RESERVED_DEMO_OWNER_ID = "__demo__"
SCHEMA_EMBEDDING_DIMENSIONS = 768

_PLACEHOLDER_MARKERS = (
    "replace-me",
    "your-neon-",
    "your-api-audience",
    "your-region",
    "user:password@host",
    "configure-current-supported-model",
)


def is_missing_or_placeholder(value: str | SecretStr | None) -> bool:
    if value is None:
        return True
    raw = value.get_secret_value() if isinstance(value, SecretStr) else value
    cleaned = raw.strip().lower()
    if not cleaned:
        return True
    return any(marker in cleaned for marker in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    """Authoritative backend settings aligned with CONTRACTS.md Section 5."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # App/runtime
    app_version: str = Field(default=APP_VERSION)
    app_env: Literal["development", "staging", "production", "test"] = "development"
    api_host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    frontend_origins: str = "http://localhost:3000,http://localhost:5173"
    cors_expose_headers: str = (
        "Accept-Ranges, Content-Range, Content-Length, ETag, Retry-After"
    )
    offline_demo_mode: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Neon Postgres + Neon Auth
    database_url: SecretStr | None = None
    neon_auth_url: str | None = None
    neon_auth_issuer: str | None = None
    neon_auth_audience: str | None = None
    neon_auth_jwks_url: str | None = None

    # Neon S3-compatible Object Storage (private bucket)
    object_storage_endpoint: str | None = None
    object_storage_region: str = "auto"
    object_storage_bucket: str = "coursework-pdfs"
    object_storage_access_key_id: SecretStr | None = None
    object_storage_secret_access_key: SecretStr | None = None
    object_storage_addressing_style: Literal["path", "virtual"] = "path"
    pdf_cache_max_age_seconds: int = Field(default=86400, ge=0)

    # Upload, OCR, quotas, and ingestion
    max_upload_mb: int = Field(default=40, ge=1)
    max_pdf_pages: int = Field(default=500, ge=1)
    max_ocr_pages: int = Field(default=40, ge=0)
    max_user_storage_mb: int = Field(default=100, ge=1)
    max_user_sources: int = Field(default=10, ge=1)
    max_global_object_storage_mb: int = Field(default=4500, ge=1)
    max_global_db_usage_mb: int = Field(default=850, ge=1)
    max_monthly_pdf_transfer_mb: int = Field(default=3000, ge=1)
    ocr_min_text_chars: int = Field(default=40, ge=0)
    ocr_render_dpi: int = Field(default=150, ge=72, le=600)
    ocr_max_page_pixels: int = Field(default=12_000_000, ge=100_000)
    ocr_page_timeout_seconds: int = Field(default=30, ge=1)
    ingestion_stale_timeout_seconds: int = Field(default=300, ge=30)
    embedding_batch_size: int = Field(default=64, ge=1, le=512)
    embedding_max_retries: int = Field(default=5, ge=0, le=20)
    embedding_backoff_base_seconds: float = Field(default=1.0, gt=0)

    # Embeddings and retrieval
    embedding_provider: str = "google"
    embedding_model: str = "configure-current-supported-model"
    embedding_dimensions: int = SCHEMA_EMBEDDING_DIMENSIONS
    max_history_turns: int = Field(default=3, ge=0, le=20)
    max_context_tokens: int = Field(default=3500, ge=256)
    rrf_k: int = Field(default=60, ge=1)
    dense_candidate_limit: int = Field(default=30, ge=1)
    lexical_candidate_limit: int = Field(default=30, ge=1)
    retrieval_top_k: int = Field(default=8, ge=1)
    abstention_threshold: float | None = None

    # LLM providers (server-side secrets)
    llm_primary: Literal["groq", "gemini"] = "groq"
    llm_fallback: Literal["gemini", "groq", "none"] = "gemini"
    groq_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    llm_primary_model: str = "configure-current-supported-model"
    llm_fallback_model: str = "configure-current-supported-model"
    llm_request_timeout_seconds: int = Field(default=60, ge=1)

    web_search_provider: Literal["none", "tavily"] = "none"
    tavily_api_key: SecretStr | None = None

    # Rate limits and proxy trust
    trusted_proxy_hosts: str = "127.0.0.1,::1,testclient"
    rate_limit_user_per_minute: int = Field(default=20, ge=1)
    rate_limit_ip_per_minute: int = Field(default=10, ge=1)
    rate_limit_uploads_per_hour: int = Field(default=10, ge=1)

    # Demo metadata
    demo_workspace_id: str = DEMO_WORKSPACE_ID
    demo_workspace_name: str = DEMO_WORKSPACE_NAME

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("abstention_threshold", mode="before")
    @classmethod
    def _parse_abstention_threshold(cls, value: object) -> float | None:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned or cleaned.lower() == "configure-after-evaluation":
                return None
            return float(cleaned)
        raise ValueError("ABSTENTION_THRESHOLD must be a float or placeholder string")

    @model_validator(mode="after")
    def _validate_invariants(self) -> Settings:
        if self.embedding_dimensions != SCHEMA_EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"EMBEDDING_DIMENSIONS must be {SCHEMA_EMBEDDING_DIMENSIONS}. Changing it "
                "requires a reviewed database migration and re-embedding."
            )
        if self.max_ocr_pages > self.max_pdf_pages:
            raise ValueError("MAX_OCR_PAGES cannot exceed MAX_PDF_PAGES")
        if self.max_upload_mb > self.max_user_storage_mb:
            raise ValueError("MAX_UPLOAD_MB cannot exceed MAX_USER_STORAGE_MB")
        if not self.frontend_origins_list:
            raise ValueError("FRONTEND_ORIGINS must contain at least one origin")

        if not self.offline_demo_mode:
            missing: list[str] = []
            required_live = {
                "DATABASE_URL": self.database_url,
                "NEON_AUTH_ISSUER": self.neon_auth_issuer,
                "NEON_AUTH_AUDIENCE": self.neon_auth_audience,
                "NEON_AUTH_JWKS_URL": self.neon_auth_jwks_url,
                "OBJECT_STORAGE_ENDPOINT": self.object_storage_endpoint,
                "OBJECT_STORAGE_BUCKET": self.object_storage_bucket,
                "OBJECT_STORAGE_ACCESS_KEY_ID": self.object_storage_access_key_id,
                "OBJECT_STORAGE_SECRET_ACCESS_KEY": self.object_storage_secret_access_key,
            }
            for env_name, env_val in required_live.items():
                if is_missing_or_placeholder(env_val):
                    missing.append(env_name)
            if missing:
                raise ValueError(
                    "Live mode (OFFLINE_DEMO_MODE=false) requires non-placeholder values for: "
                    + ", ".join(missing)
                )
        return self

    @property
    def frontend_origins_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.frontend_origins.split(",") if o.strip()]

    @property
    def cors_expose_headers_list(self) -> list[str]:
        return [h.strip() for h in self.cors_expose_headers.split(",") if h.strip()]

    @property
    def trusted_proxy_hosts_list(self) -> list[str]:
        return [h.strip() for h in self.trusted_proxy_hosts.split(",") if h.strip()]

    @property
    def database_url_str(self) -> str | None:
        return self.database_url.get_secret_value() if self.database_url else None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
