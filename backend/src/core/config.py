from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

_DEFAULT_STATIC_VERSION_FILE = (
    Path(__file__).resolve().parent.parent.parent / "static" / "VERSION"
)

_DEV_SECRETS = {
    "dev-jwt-secret-change-in-prod",
    "dev-secret-change-in-prod",
    "dev-bootstrap-secret-change-in-prod",
    "dev-credential-key-change-in-prod",
}


def resolve_app_version(
    static_version_file: Path | None = None, env_version: str | None = None
) -> str:
    version_file = (
        static_version_file
        if static_version_file is not None
        else _DEFAULT_STATIC_VERSION_FILE
    )
    if version_file.is_file():
        file_val = version_file.read_text(encoding="utf-8").strip().lstrip("v").strip()
        if file_val:
            return file_val
    raw_env = (
        env_version if env_version is not None else os.environ.get("APP_VERSION", "")
    )
    env_val = raw_env.strip().lstrip("v").strip()
    if env_val:
        return env_val
    return "dev"


class Settings(BaseSettings):
    database_url: str = "sqlite+aiosqlite:////data/garmincoach.db"
    environment: str = "development"
    app_version: str = ""
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:3000"]

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",")]
        return v

    # JWT / Auth
    jwt_secret: str = "dev-jwt-secret-change-in-prod"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7

    # Garmin token encryption
    garmincoach_secret_key: str = "dev-secret-change-in-prod"

    # Garmin credential encryption
    garmin_credential_key: str = "dev-credential-key-change-in-prod"

    # Admin bootstrap
    bootstrap_secret: str = "dev-bootstrap-secret-change-in-prod"

    # Google OAuth
    google_client_id: str = ""

    # Fixie proxy for Garmin OAuth (production only — avoids 429 from shared IPs)
    fixie_url: str = ""

    # Garmin auth version seed — initial value for SystemConfig table
    garmin_auth_version: str = "v1"

    # Gemini Flash for Plan Coach chat (empty = chat disabled)
    gemini_api_key: str = ""

    @field_validator("fixie_url")
    @classmethod
    def validate_fixie_url(cls, v: str) -> str:
        if not v:
            return v
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("FIXIE_URL must be a valid http or https URL")
        return v

    model_config = {"env_file": ".env"}

    @model_validator(mode="after")
    def enforce_prod_secrets(self) -> Settings:
        self.app_version = resolve_app_version(env_version=self.app_version)
        if self.environment == "production":
            if self.jwt_secret in _DEV_SECRETS:
                raise ValueError(
                    "JWT_SECRET must be set to a strong secret in production"
                )
            if self.garmincoach_secret_key in _DEV_SECRETS:
                raise ValueError("GARMINCOACH_SECRET_KEY must be set in production")
            if self.garmin_credential_key in _DEV_SECRETS:
                raise ValueError("GARMIN_CREDENTIAL_KEY must be set in production")
            if self.bootstrap_secret in _DEV_SECRETS:
                raise ValueError("BOOTSTRAP_SECRET must be set in production")
            if not self.google_client_id:
                raise ValueError("GOOGLE_CLIENT_ID must be set in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
