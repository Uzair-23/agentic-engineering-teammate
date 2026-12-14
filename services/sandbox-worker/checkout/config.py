from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import AnyHttpUrl, BeforeValidator, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from checkout.exceptions import CheckoutConfigurationError


def _empty_str_to_default_api_url(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return "https://api.github.com"
    return value


class CheckoutSettings(BaseSettings):
    """Validated runtime settings for the sandbox checkout CLI."""

    model_config = SettingsConfigDict(case_sensitive=True, extra="ignore")

    GITHUB_APP_ID: int = Field(ge=1)
    GITHUB_APP_PRIVATE_KEY_PATH: Path
    GITHUB_API_BASE_URL: Annotated[
        AnyHttpUrl,
        BeforeValidator(_empty_str_to_default_api_url),
    ] = AnyHttpUrl("https://api.github.com")
    CHECKOUT_WORKSPACE_ROOT: Path = Path("/workspace")
    REPO_MAX_SIZE_MB: int = Field(default=50, ge=1)
    REPO_MAX_FILE_COUNT: int = Field(default=1000, ge=1)
    CHECKOUT_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0)

    @field_validator("GITHUB_APP_PRIVATE_KEY_PATH")
    @classmethod
    def _validate_private_key_path(cls, value: Path) -> Path:
        if not value.exists() or not value.is_file():
            raise ValueError("configured private key file does not exist")
        return value

    @field_validator("GITHUB_API_BASE_URL")
    @classmethod
    def _validate_api_url(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        if value.query or value.fragment:
            raise ValueError("GITHUB_API_BASE_URL must not include query or fragment")
        return value


def format_checkout_config_error(exc: ValidationError) -> str:
    """Format settings errors without echoing secret input values."""
    details = [
        f"- {'.'.join(str(part) for part in err['loc']) or 'settings'}: {err['msg']}"
        for err in exc.errors()
    ]
    return "Invalid or missing sandbox checkout configuration:\n" + "\n".join(details)


def load_checkout_settings() -> CheckoutSettings:
    """Load and validate checkout settings from environment variables."""
    try:
        return CheckoutSettings()
    except ValidationError as exc:
        raise CheckoutConfigurationError(format_checkout_config_error(exc)) from exc
