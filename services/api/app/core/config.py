from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import (
    AnyHttpUrl,
    BeforeValidator,
    EmailStr,
    PostgresDsn,
    RedisDsn,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

_HTTP_URL_ADAPTER = TypeAdapter(AnyHttpUrl)


def _normalize_lower(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _normalize_upper(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().upper()
    return value


class ConfigurationError(RuntimeError):
    """Raised when required application settings are missing or invalid."""


class Settings(BaseSettings):
    """Validated runtime configuration for the FastAPI service."""

    model_config = SettingsConfigDict(
        case_sensitive=True,
        extra="ignore",
    )

    ENVIRONMENT: Annotated[Environment, BeforeValidator(_normalize_lower)]
    LOG_LEVEL: Annotated[LogLevel, BeforeValidator(_normalize_upper)]
    DATABASE_URL: PostgresDsn
    REDIS_URL: RedisDsn
    CORS_ORIGINS: Annotated[list[str], NoDecode]
    DEV_USER_EMAIL: EmailStr

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: Any) -> list[str]:
        raw_items: list[str]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("must contain at least one valid HTTP(S) origin")
            if stripped.startswith("["):
                try:
                    decoded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        "must be valid JSON or a comma-separated list of URLs"
                    ) from exc
                if not isinstance(decoded, list) or not all(
                    isinstance(item, str) for item in decoded
                ):
                    raise ValueError("must be a list of origin URL strings")
                raw_items = [item.strip() for item in decoded if item.strip()]
            else:
                raw_items = [item.strip() for item in stripped.split(",") if item.strip()]
        elif isinstance(value, list):
            if not all(isinstance(item, str) for item in value):
                raise ValueError("must be a list of origin URL strings")
            raw_items = [item.strip() for item in value if item.strip()]
        else:
            raise ValueError("must be a list of origin URLs or a comma-separated string")

        if not raw_items:
            raise ValueError("must contain at least one valid HTTP(S) origin")

        validated: list[str] = []
        for item in raw_items:
            url = _HTTP_URL_ADAPTER.validate_python(item)
            if url.path not in ("", "/") or url.query or url.fragment:
                raise ValueError(
                    f"origin {item!r} must only include scheme, host, and optional port"
                )
            validated.append(str(url).rstrip("/"))
        return validated


def format_settings_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors without exposing sensitive input values."""
    details: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "settings"
        details.append(f"- {loc}: {err['msg']}")
    return "Invalid or missing API configuration:\n" + "\n".join(details)


def load_settings() -> Settings:
    """Load and validate application settings, failing fast with a clear error."""
    try:
        return Settings()
    except ValidationError as exc:
        raise ConfigurationError(format_settings_error(exc)) from exc
