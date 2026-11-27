"""All configuration comes from environment variables (12-factor).

Nothing secret has a default. In production the app refuses to start with an
unsafe configuration instead of quietly running with one.
"""
from __future__ import annotations

import os
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- runtime -----------------------------------------------------------
    env: str = Field("development", description="development | test | production")
    # Shown on /health so you know which build is live. Render injects RENDER_GIT_COMMIT.
    app_version: str = Field(default_factory=lambda: os.environ.get("RENDER_GIT_COMMIT", "dev")[:12])
    log_level: str = "INFO"

    # --- database ----------------------------------------------------------
    database_url: str = "sqlite:///./local-dev.db"
    db_pool_size: int = 5

    # --- auth --------------------------------------------------------------
    session_ttl_hours: int = 12
    bcrypt_rounds: int = 12  # tests lower this; production keeps 12
    cookie_secure: bool = True

    # --- storage -----------------------------------------------------------
    storage_backend: str = "local"  # local | supabase
    local_storage_dir: str = "./.local-storage"
    supabase_url: str = ""
    supabase_service_key: str = ""
    supabase_bucket: str = "po-documents"
    signed_url_ttl_seconds: int = 60

    # --- uploads / extraction ---------------------------------------------
    max_upload_mb: int = 5
    max_pdf_pages: int = 20
    ocr_enabled: bool = True
    ocr_max_pages: int = 3
    ocr_dpi: int = 300
    ocr_timeout_seconds: int = 40

    # --- bootstrap ---------------------------------------------------------
    auto_seed_users: bool = False
    seed_password: str = ""  # one password for the four review accounts

    @field_validator("database_url")
    @classmethod
    def _normalise_db_url(cls, v: str) -> str:
        # Neon / Render / Supabase hand out postgres:// or postgresql:// URLs;
        # SQLAlchemy needs the driver spelled out to use psycopg 3.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            v = "postgresql+psycopg://" + v[len("postgresql://"):]
        return v

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    def assert_safe_for_production(self) -> None:
        """Fail fast on a misconfigured production deploy (Core B: secrets, storage)."""
        if not self.is_production:
            return
        problems = []
        if not self.database_url.startswith("postgresql"):
            problems.append("DATABASE_URL must point at a hosted Postgres in production")
        if self.storage_backend != "supabase":
            problems.append("STORAGE_BACKEND must be 'supabase' in production (not the server disk)")
        if self.storage_backend == "supabase" and not (self.supabase_url and self.supabase_service_key):
            problems.append("SUPABASE_URL and SUPABASE_SERVICE_KEY are required")
        if not self.cookie_secure:
            problems.append("COOKIE_SECURE must be true in production")
        if problems:
            raise RuntimeError("Unsafe production configuration: " + "; ".join(problems))


@lru_cache
def get_settings() -> Settings:
    return Settings()
