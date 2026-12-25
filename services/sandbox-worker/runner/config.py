from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AnyHttpUrl,
    BeforeValidator,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from runner.exceptions import SandboxConfigurationError

Environment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def _empty_str_to_none(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _empty_str_to_default_api_url(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return "https://api.github.com"
    return value


def _normalize_lower(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _normalize_upper(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().upper()
    return value


class SandboxManagerSettings(BaseSettings):
    """Validated runtime settings for the sandbox-manager service."""

    model_config = SettingsConfigDict(case_sensitive=True, extra="ignore")

    ENVIRONMENT: Annotated[Environment, BeforeValidator(_normalize_lower)] = "development"
    LOG_LEVEL: Annotated[LogLevel, BeforeValidator(_normalize_upper)] = "INFO"

    SANDBOX_API_TOKEN: Annotated[SecretStr | None, BeforeValidator(_empty_str_to_none)] = None
    SANDBOX_PYTHON_IMAGE: str = "agentic-sandbox-python:local"
    SANDBOX_CHECKOUT_IMAGE: str = "agentic-sandbox-checkout:local"

    SANDBOX_CPUS: float = Field(default=1.0, gt=0.0, le=8.0)
    SANDBOX_MEMORY_MB: int = Field(default=1024, ge=64, le=16384)
    SANDBOX_PIDS_LIMIT: int = Field(default=128, ge=8, le=4096)
    SANDBOX_COMMAND_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0, le=1800.0)
    SANDBOX_MAX_LIFETIME_MINUTES: int = Field(default=30, ge=1, le=240)
    TEST_RELEVANT_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0, le=1800.0)
    TEST_BROAD_TIMEOUT_SECONDS: float = Field(default=300.0, gt=0.0, le=1800.0)
    TEST_BROAD_MAX_TESTS: int = Field(default=500, ge=1, le=10000)

    SANDBOX_DEPENDENCY_INSTALL_ENABLED: bool = False
    SANDBOX_DEPS_NETWORK: str = "dep_egress_internal"
    SANDBOX_EGRESS_PROXY_URL: str = "http://egress-proxy:3128"
    SANDBOX_DEPS_MAX_MB: int = Field(default=256, ge=16, le=4096)
    SANDBOX_DEPS_INSTALL_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0, le=600.0)
    SANDBOX_MAX_WORKSPACE_MB: int = Field(default=500, ge=10, le=10240)
    SANDBOX_MAX_CONCURRENT: int = Field(default=2, ge=1, le=32)
    SANDBOX_OUTPUT_MAX_KB: int = Field(default=64, ge=1, le=4096)
    SANDBOX_EXPORT_MAX_FILES: int = Field(default=20, ge=1, le=100)
    SANDBOX_EXPORT_MAX_FILE_BYTES: int = Field(default=262_144, ge=1024, le=5_242_880)
    SANDBOX_EXPORT_MAX_TOTAL_BYTES: int = Field(default=1_048_576, ge=1024, le=10_485_760)

    SANDBOX_FSIZE_LIMIT_MB: int = Field(default=32, ge=1, le=1024)
    SANDBOX_NOFILE_LIMIT: int = Field(default=256, ge=32, le=65536)
    SANDBOX_TMPFS_MB: int = Field(default=64, ge=8, le=1024)
    SANDBOX_REAPER_INTERVAL_SECONDS: float = Field(default=30.0, ge=1.0, le=3600.0)

    GITHUB_APP_ID: Annotated[int | None, BeforeValidator(_empty_str_to_none)] = Field(
        default=None,
        ge=1,
    )
    GITHUB_APP_PRIVATE_KEY_PATH: Annotated[Path | None, BeforeValidator(_empty_str_to_none)] = None
    GITHUB_API_BASE_URL: Annotated[
        AnyHttpUrl,
        BeforeValidator(_empty_str_to_default_api_url),
    ] = AnyHttpUrl("https://api.github.com")
    REPO_MAX_SIZE_MB: int = Field(default=50, ge=1)
    REPO_MAX_FILE_COUNT: int = Field(default=1000, ge=1)
    CHECKOUT_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0)

    @field_validator("GITHUB_API_BASE_URL")
    @classmethod
    def _validate_api_url(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        if value.query or value.fragment:
            raise ValueError("GITHUB_API_BASE_URL must not include query or fragment")
        return value

    def require_api_token(self) -> str:
        """Return validated SANDBOX_API_TOKEN or fail fast if unconfigured."""
        if self.SANDBOX_API_TOKEN is None:
            raise SandboxConfigurationError("SANDBOX_API_TOKEN must be configured")
        token = self.SANDBOX_API_TOKEN.get_secret_value().strip()
        if len(token) < 16:
            raise SandboxConfigurationError("SANDBOX_API_TOKEN must be at least 16 characters")
        return token


def format_sandbox_config_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors without echoing secret values."""
    details = [
        f"- {'.'.join(str(part) for part in err['loc']) or 'settings'}: {err['msg']}"
        for err in exc.errors()
    ]
    return "Invalid or missing sandbox-manager configuration:\n" + "\n".join(details)


def load_sandbox_settings() -> SandboxManagerSettings:
    """Load and validate sandbox-manager settings from environment variables."""
    try:
        return SandboxManagerSettings()
    except ValidationError as exc:
        raise SandboxConfigurationError(format_sandbox_config_error(exc)) from exc
