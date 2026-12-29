from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AnyHttpUrl,
    BeforeValidator,
    EmailStr,
    Field,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

_HTTP_URL_ADAPTER = TypeAdapter(AnyHttpUrl)
_GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_MIN_WEBHOOK_SECRET_LENGTH = 16
_MIN_STATE_SIGNING_SECRET_LENGTH = 32


def _normalize_lower(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _normalize_upper(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().upper()
    return value


def _empty_str_to_none(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _strip_optional_secret(value: Any) -> Any:
    if isinstance(value, SecretStr):
        stripped = value.get_secret_value().strip()
        return SecretStr(stripped) if stripped else None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _validate_http_url_no_query(url: AnyHttpUrl) -> AnyHttpUrl:
    if url.query or url.fragment:
        raise ValueError("URL must not include query parameters or fragments")
    return url


def _field_error(field: str, message: str) -> InitErrorDetails:
    return {
        "type": "value_error",
        "loc": (field,),
        "input": None,
        "ctx": {"error": ValueError(message)},
    }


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

    GITHUB_INTEGRATION_ENABLED: bool = False
    GITHUB_WRITE_ENABLED: bool = False
    PR_BRANCH_PREFIX: str = "agent/"
    FINAL_REVIEW_TIMEOUT_MINUTES: int = Field(default=1440, ge=1)
    PR_BODY_MAX_CHARS: int = Field(default=20000, ge=500, le=65536)
    PR_AUTO_RETRY_ATTEMPTS: int = Field(default=3, ge=0, le=10)
    GITHUB_APP_ID: Annotated[int | None, BeforeValidator(_empty_str_to_none)] = Field(
        default=None,
        ge=1,
    )
    GITHUB_APP_SLUG: Annotated[str | None, BeforeValidator(_empty_str_to_none)] = None
    GITHUB_APP_PRIVATE_KEY_PATH: Annotated[Path | None, BeforeValidator(_empty_str_to_none)] = None
    GITHUB_WEBHOOK_SECRET: Annotated[SecretStr | None, BeforeValidator(_strip_optional_secret)] = (
        None
    )
    STATE_SIGNING_SECRET: Annotated[SecretStr | None, BeforeValidator(_strip_optional_secret)] = (
        None
    )
    WEB_BASE_URL: Annotated[AnyHttpUrl | None, BeforeValidator(_empty_str_to_none)] = None
    GITHUB_API_BASE_URL: AnyHttpUrl = AnyHttpUrl("https://api.github.com")

    REPO_MAX_SIZE_MB: int = Field(default=50, ge=1)
    REPO_MAX_FILE_COUNT: int = Field(default=1000, ge=1)
    ISSUE_MAX_COMMENTS: int = Field(default=50, ge=1)
    ISSUE_MAX_BODY_CHARS: int = Field(default=16000, ge=1)
    SUPPORTED_LANGUAGES: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["python"],
    )

    # SSE & Event Streaming
    SSE_HEARTBEAT_SECONDS: int = Field(default=15, ge=1, le=120)
    SSE_MAX_STREAM_SECONDS: int = Field(default=1800, ge=1, le=86400)
    SSE_MAX_CONCURRENT_STREAMS_PER_USER: int = Field(default=5, ge=1, le=50)
    SSE_OVERLAP_WINDOW_SIZE: int = Field(default=10, ge=1, le=200)
    EVENT_DATA_MAX_BYTES: int = Field(default=4096, ge=512, le=65536)

    # Reliability, Concurrency & Admin Controls
    NEW_TASKS_ENABLED: bool = True
    MAX_ACTIVE_TASKS_PER_USER: int = Field(default=2, ge=1, le=50)
    MAX_ACTIVE_TASKS_PER_REPOSITORY: int = Field(default=1, ge=1, le=20)
    USER_DAILY_TOKEN_LIMIT: Annotated[int | None, BeforeValidator(_empty_str_to_none)] = Field(
        default=None,
        ge=1,
    )
    ADMIN_EMAILS: Annotated[list[str], NoDecode] = Field(default_factory=list)
    METRICS_TOKEN: Annotated[SecretStr | None, BeforeValidator(_strip_optional_secret)] = None

    # Authentication, Sessions, Eval Service Account & API Hardening
    AUTH_MODE: Literal["dev", "github"] = "dev"
    GITHUB_APP_CLIENT_ID: Annotated[str | None, BeforeValidator(_empty_str_to_none)] = None
    GITHUB_APP_CLIENT_SECRET: Annotated[
        SecretStr | None, BeforeValidator(_strip_optional_secret)
    ] = None
    GITHUB_OAUTH_AUTHORIZE_URL: AnyHttpUrl = AnyHttpUrl("https://github.com/login/oauth/authorize")
    GITHUB_OAUTH_TOKEN_URL: AnyHttpUrl = AnyHttpUrl("https://github.com/login/oauth/access_token")
    ALLOWED_GITHUB_LOGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)
    SESSION_IDLE_TTL_SECONDS: int = Field(default=1800, ge=60, le=86400)
    SESSION_ABSOLUTE_TTL_SECONDS: int = Field(default=43200, ge=300, le=604800)
    COOKIE_SECURE: bool | None = None

    EVAL_SERVICE_TOKEN: Annotated[SecretStr | None, BeforeValidator(_strip_optional_secret)] = None
    EVAL_ALLOWED_REPOS: Annotated[list[str], NoDecode] = Field(default_factory=list)

    TRUSTED_PROXY_IPS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["127.0.0.1", "::1"],
    )
    MAX_REQUEST_BODY_BYTES: int = Field(default=1_048_576, ge=1024, le=50_000_000)
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_GENERAL_PER_MINUTE: int = Field(default=120, ge=1)
    RATE_LIMIT_TASK_CREATE_PER_MINUTE: int = Field(default=10, ge=1)
    RATE_LIMIT_DECISION_PER_MINUTE: int = Field(default=20, ge=1)
    RATE_LIMIT_LOGIN_PER_MINUTE: int = Field(default=15, ge=1)

    def effective_cookie_secure(self) -> bool:
        """Return whether session/CSRF cookies require HTTPS."""
        if self.COOKIE_SECURE is not None:
            return self.COOKIE_SECURE
        return self.ENVIRONMENT != "development"

    def session_cookie_name(self) -> str:
        """Return __Host-session when Secure cookies are active, else session for local HTTP."""
        return "__Host-session" if self.effective_cookie_secure() else "session"

    def csrf_cookie_name(self) -> str:
        """Return __Host-csrf when Secure cookies are active, else csrf_token for local HTTP."""
        return "__Host-csrf" if self.effective_cookie_secure() else "csrf_token"

    # LLM Pricing & Limit Visibility (read-only estimates for API usage endpoints)
    LLM_PRIMARY_MODEL: str = "openai/gpt-oss-120b"
    LLM_PRIMARY_RPM: int = Field(default=30, ge=1)
    LLM_PRIMARY_RPD: int = Field(default=1000, ge=1)
    LLM_PRIMARY_TPM: int = Field(default=8000, ge=1)
    LLM_PRIMARY_TPD: int = Field(default=200000, ge=1)
    LLM_FALLBACK_MODEL: Annotated[str | None, BeforeValidator(_empty_str_to_none)] = None
    LLM_FALLBACK_ENABLED: bool = False
    LLM_FALLBACK_RPM: int = Field(default=30, ge=1)
    LLM_FALLBACK_RPD: int = Field(default=1000, ge=1)
    LLM_FALLBACK_TPM: int = Field(default=8000, ge=1)
    LLM_FALLBACK_TPD: int = Field(default=200000, ge=1)
    LLM_PRICE_TABLE: Annotated[dict[str, dict[str, float]], NoDecode] = Field(
        default_factory=dict,
    )

    @field_validator("LLM_PRICE_TABLE", mode="before")
    @classmethod
    def _parse_llm_price_table(cls, value: Any) -> dict[str, dict[str, float]]:
        if value is None:
            return {}
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError("LLM_PRICE_TABLE must be valid JSON") from exc
        elif isinstance(value, dict):
            decoded = value
        else:
            raise ValueError("LLM_PRICE_TABLE must be a JSON object mapping model to prices")

        if not isinstance(decoded, dict):
            raise ValueError("LLM_PRICE_TABLE must be a JSON object")

        validated: dict[str, dict[str, float]] = {}
        for model_id, entry in decoded.items():
            if not isinstance(model_id, str) or not model_id.strip():
                raise ValueError("LLM_PRICE_TABLE keys must be non-empty model names")
            if not isinstance(entry, dict):
                raise ValueError(f"LLM_PRICE_TABLE[{model_id!r}] must be an object")
            inp = entry.get("input_per_mtok")
            out = entry.get("output_per_mtok")
            if not isinstance(inp, (int, float)) or not isinstance(out, (int, float)):
                raise ValueError(
                    f"LLM_PRICE_TABLE[{model_id!r}] must include numeric "
                    "input_per_mtok and output_per_mtok"
                )
            if inp < 0 or out < 0:
                raise ValueError(f"LLM_PRICE_TABLE[{model_id!r}] prices must be non-negative")
            validated[model_id.strip()] = {
                "input_per_mtok": float(inp),
                "output_per_mtok": float(out),
            }
        return validated

    @field_validator("SUPPORTED_LANGUAGES", mode="before")
    @classmethod
    def _parse_supported_languages(cls, value: Any) -> list[str]:
        raw_items: list[str]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("must contain at least one supported language")
            if stripped.startswith("["):
                try:
                    decoded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        "must be valid JSON or a comma-separated list of languages"
                    ) from exc
                if not isinstance(decoded, list) or not all(
                    isinstance(item, str) for item in decoded
                ):
                    raise ValueError("must be a list of language strings")
                raw_items = [item.strip().lower() for item in decoded if item.strip()]
            else:
                raw_items = [item.strip().lower() for item in stripped.split(",") if item.strip()]
        elif isinstance(value, list):
            if not all(isinstance(item, str) for item in value):
                raise ValueError("must be a list of language strings")
            raw_items = [item.strip().lower() for item in value if item.strip()]
        else:
            raise ValueError("must be a list of language names or a comma-separated string")

        if not raw_items:
            raise ValueError("must contain at least one supported language")
        return list(dict.fromkeys(raw_items))

    @field_validator("ADMIN_EMAILS", mode="before")
    @classmethod
    def _parse_admin_emails(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                decoded = json.loads(stripped)
                if not isinstance(decoded, list) or not all(
                    isinstance(item, str) for item in decoded
                ):
                    raise ValueError("ADMIN_EMAILS must be a list of email strings")
                return list(dict.fromkeys(item.strip().lower() for item in decoded if item.strip()))
            return list(
                dict.fromkeys(item.strip().lower() for item in stripped.split(",") if item.strip())
            )
        if isinstance(value, list):
            if not all(isinstance(item, str) for item in value):
                raise ValueError("ADMIN_EMAILS must be a list of email strings")
            return list(dict.fromkeys(item.strip().lower() for item in value if item.strip()))
        raise ValueError("ADMIN_EMAILS must be a list of emails or a comma-separated string")

    @field_validator("GITHUB_APP_SLUG")
    @classmethod
    def _validate_github_app_slug(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _GITHUB_SLUG_RE.fullmatch(value):
            raise ValueError("must be a valid GitHub App slug using letters, digits, and hyphens")
        return value

    @field_validator("GITHUB_API_BASE_URL")
    @classmethod
    def _validate_github_api_base_url(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        return _validate_http_url_no_query(value)

    @field_validator("WEB_BASE_URL")
    @classmethod
    def _validate_web_base_url(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is None:
            return None
        return _validate_http_url_no_query(value)

    @model_validator(mode="after")
    def _validate_github_integration_requirements(self) -> Settings:
        if not self.GITHUB_INTEGRATION_ENABLED:
            return self

        errors: list[InitErrorDetails] = []
        required_message = "is required when GITHUB_INTEGRATION_ENABLED=true"

        for field_name in ("GITHUB_APP_ID", "GITHUB_APP_SLUG", "WEB_BASE_URL"):
            if getattr(self, field_name) is None:
                errors.append(_field_error(field_name, required_message))

        if self.GITHUB_APP_PRIVATE_KEY_PATH is None:
            errors.append(_field_error("GITHUB_APP_PRIVATE_KEY_PATH", required_message))
        else:
            key_path_error = self._check_private_key_path(self.GITHUB_APP_PRIVATE_KEY_PATH)
            if key_path_error is not None:
                errors.append(_field_error("GITHUB_APP_PRIVATE_KEY_PATH", key_path_error))

        for field_name, min_len in (
            ("GITHUB_WEBHOOK_SECRET", _MIN_WEBHOOK_SECRET_LENGTH),
            ("STATE_SIGNING_SECRET", _MIN_STATE_SIGNING_SECRET_LENGTH),
        ):
            secret_value: SecretStr | None = getattr(self, field_name)
            if secret_value is None:
                errors.append(_field_error(field_name, required_message))
            elif len(secret_value.get_secret_value()) < min_len:
                errors.append(_field_error(field_name, f"must be at least {min_len} characters"))

        if errors:
            raise ValidationError.from_exception_data(self.__class__.__name__, errors)

        return self

    @model_validator(mode="after")
    def _validate_security_requirements(self) -> Settings:
        errors: list[InitErrorDetails] = []
        if self.AUTH_MODE == "dev" and self.ENVIRONMENT in {"staging", "production"}:
            errors.append(
                _field_error(
                    "AUTH_MODE",
                    "dev auth mode is forbidden outside development",
                )
            )
        if self.AUTH_MODE == "github":
            if not self.GITHUB_APP_CLIENT_ID:
                errors.append(
                    _field_error(
                        "GITHUB_APP_CLIENT_ID",
                        "is required when AUTH_MODE=github",
                    )
                )
            if self.GITHUB_APP_CLIENT_SECRET is None:
                errors.append(
                    _field_error(
                        "GITHUB_APP_CLIENT_SECRET",
                        "is required when AUTH_MODE=github",
                    )
                )
            if self.WEB_BASE_URL is None:
                errors.append(
                    _field_error(
                        "WEB_BASE_URL",
                        "is required when AUTH_MODE=github",
                    )
                )
            if not self.ALLOWED_GITHUB_LOGINS:
                errors.append(
                    _field_error(
                        "ALLOWED_GITHUB_LOGINS",
                        "must list at least one GitHub login when AUTH_MODE=github",
                    )
                )
        if self.EVAL_SERVICE_TOKEN is not None and self.ENVIRONMENT == "production":
            errors.append(
                _field_error(
                    "EVAL_SERVICE_TOKEN",
                    "must not be configured in production",
                )
            )
        if errors:
            raise ValidationError.from_exception_data(self.__class__.__name__, errors)
        return self

    @field_validator(
        "ALLOWED_GITHUB_LOGINS",
        "EVAL_ALLOWED_REPOS",
        "TRUSTED_PROXY_IPS",
        mode="before",
    )
    @classmethod
    def _parse_str_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                decoded = json.loads(stripped)
                if not isinstance(decoded, list) or not all(
                    isinstance(item, str) for item in decoded
                ):
                    raise ValueError("must be a list of strings")
                return list(dict.fromkeys(item.strip().lower() for item in decoded if item.strip()))
            return list(
                dict.fromkeys(item.strip().lower() for item in stripped.split(",") if item.strip())
            )
        if isinstance(value, list):
            if not all(isinstance(item, str) for item in value):
                raise ValueError("must be a list of strings")
            return list(dict.fromkeys(item.strip().lower() for item in value if item.strip()))
        raise ValueError("must be a list of strings or a comma-separated string")

    @staticmethod
    def _check_private_key_path(key_path: Path) -> str | None:
        if not key_path.exists():
            return "configured private key file does not exist"
        if not key_path.is_file():
            return "configured private key path must be a file"
        try:
            # Verify readability without retaining or logging key contents.
            with key_path.open("rb") as handle:
                first_byte = handle.read(1)
        except OSError:
            return "configured private key file is not readable"
        if not first_byte:
            return "configured private key file is empty"
        return None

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
