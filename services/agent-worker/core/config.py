from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AnyHttpUrl,
    BeforeValidator,
    Field,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    ValidationError,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "test", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
PrimaryProvider = Literal["groq"]
FallbackProvider = Literal["groq"]


def _strip_str(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip()
    return value


def _normalize_lower(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _normalize_upper(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().upper()
    return value


def _empty_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


NonEmptyStr = Annotated[str, BeforeValidator(_strip_str), Field(min_length=1)]
NonNegativeFloat = Annotated[float, Field(ge=0.0)]
OptionalPrice = Annotated[NonNegativeFloat | None, BeforeValidator(_empty_to_none)]


class ConfigurationError(RuntimeError):
    """Raised when required agent-worker settings are missing or invalid."""


class WorkerSettings(BaseSettings):
    """Validated runtime configuration for the agent-worker service."""

    model_config = SettingsConfigDict(
        case_sensitive=True,
        extra="ignore",
    )

    GROQ_API_KEY: SecretStr

    LLM_PRIMARY_PROVIDER: Annotated[PrimaryProvider, BeforeValidator(_normalize_lower)]
    LLM_PRIMARY_MODEL: NonEmptyStr
    LLM_PRIMARY_RPM: int = Field(gt=0)
    LLM_PRIMARY_RPD: int = Field(gt=0)
    LLM_PRIMARY_TPM: int = Field(gt=0)
    LLM_PRIMARY_TPD: int = Field(gt=0)
    LLM_PRIMARY_MAX_COMPLETION_TOKENS: int = Field(default=2000, gt=0)

    LLM_FALLBACK_PROVIDER: Annotated[FallbackProvider, BeforeValidator(_normalize_lower)]
    LLM_FALLBACK_MODEL: NonEmptyStr
    LLM_FALLBACK_ENABLED: bool = False
    LLM_FALLBACK_RPM: int = Field(gt=0)
    LLM_FALLBACK_RPD: int = Field(gt=0)
    LLM_FALLBACK_TPM: int = Field(gt=0)
    LLM_FALLBACK_TPD: int = Field(gt=0)
    LLM_FALLBACK_MAX_COMPLETION_TOKENS: int = Field(default=2000, gt=0)
    LLM_REVIEW_MODEL: Annotated[str | None, BeforeValidator(_empty_to_none)] = None

    LLM_MAX_REQUEST_TOKENS: int = Field(default=6000, gt=0)
    TASK_TOKEN_BUDGET: int = Field(gt=0)
    NODE_TOKEN_BUDGET_UNDERSTAND_ISSUE: int = Field(default=3000, gt=0)
    NODE_TOKEN_BUDGET_INVESTIGATE: int = Field(default=6000, gt=0)
    NODE_TOKEN_BUDGET_REFINE: int = Field(default=6000, gt=0)
    NODE_TOKEN_BUDGET_CREATE_PLAN: int = Field(default=12000, gt=0)
    NODE_TOKEN_BUDGET_REPAIR_PLAN: int = Field(default=5000, gt=0)
    NODE_TOKEN_BUDGET_GENERATE_EDITS: int = Field(default=9000, gt=0)
    NODE_TOKEN_BUDGET_REPAIR: int = Field(default=12000, gt=0)
    NODE_TOKEN_BUDGET_REVIEW: int = Field(default=6000, gt=0)
    REPAIR_MAX_ATTEMPTS: int = Field(default=2, ge=0, le=5)
    PLAN_MAX_STEPS: int = Field(default=12, ge=1)
    PLAN_MAX_FILES: int = Field(default=10, ge=1)
    CODING_MAX_FILES: int = Field(default=10, ge=1, le=50)
    CODING_MAX_REPLACEMENTS_PER_FILE: int = Field(default=10, ge=1, le=50)
    CODING_MAX_EDIT_CHARS: int = Field(default=24000, ge=100, le=200000)
    CODING_MIN_OLD_TEXT_CHARS: int = Field(default=10, ge=1, le=200)
    CODING_MAX_DIFF_LINES: int = Field(default=500, ge=10, le=10000)
    CODING_MAX_DIFF_BYTES: int = Field(default=65536, ge=1024, le=1048576)
    APPROVAL_TIMEOUT_MINUTES: int = Field(default=1440, ge=1)
    LLM_REQUEST_TIMEOUT_SECONDS: float = Field(gt=0.0)
    LLM_RATE_LIMIT_MAX_WAIT_SECONDS: float = Field(default=65.0, ge=0.0)
    LLM_MAX_TRANSIENT_RETRIES: int = Field(default=2, ge=0)

    LLM_PRIMARY_INPUT_PRICE_PER_MILLION: OptionalPrice = None
    LLM_PRIMARY_OUTPUT_PRICE_PER_MILLION: OptionalPrice = None
    LLM_FALLBACK_INPUT_PRICE_PER_MILLION: OptionalPrice = None
    LLM_FALLBACK_OUTPUT_PRICE_PER_MILLION: OptionalPrice = None

    DATABASE_URL: Annotated[PostgresDsn | None, BeforeValidator(_empty_to_none)] = None
    REDIS_URL: Annotated[RedisDsn | None, BeforeValidator(_empty_to_none)] = None
    CELERY_BROKER_URL: Annotated[RedisDsn | None, BeforeValidator(_empty_to_none)] = None

    GITHUB_INTEGRATION_ENABLED: bool = False
    GITHUB_WRITE_ENABLED: bool = False
    GITHUB_APP_ID: Annotated[int | None, BeforeValidator(_empty_to_none)] = Field(
        default=None,
        ge=1,
    )
    GITHUB_APP_PRIVATE_KEY_PATH: Annotated[Path | None, BeforeValidator(_empty_to_none)] = None
    GITHUB_API_BASE_URL: AnyHttpUrl = AnyHttpUrl("https://api.github.com")
    PR_BRANCH_PREFIX: NonEmptyStr = "agent/"
    FINAL_REVIEW_TIMEOUT_MINUTES: int = Field(default=1440, ge=1)
    PR_BODY_MAX_CHARS: int = Field(default=20000, ge=500, le=65536)
    PR_AUTO_RETRY_ATTEMPTS: int = Field(default=3, ge=0, le=10)
    CHECKOUT_WORKSPACE_ROOT: Path = Path("/workspace")
    REPO_MAX_SIZE_MB: int = Field(default=50, ge=1)
    REPO_MAX_FILE_COUNT: int = Field(default=1000, ge=1)
    CHECKOUT_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0)

    SANDBOX_MANAGER_URL: Annotated[AnyHttpUrl | None, BeforeValidator(_empty_to_none)] = None
    SANDBOX_API_TOKEN: Annotated[SecretStr | None, BeforeValidator(_empty_to_none)] = None
    SANDBOX_CLIENT_TIMEOUT_SECONDS: float = Field(default=130.0, gt=0.0)
    SANDBOX_DEPENDENCY_INSTALL_ENABLED: bool = False
    TEST_RELEVANT_TIMEOUT_SECONDS: float = Field(default=120.0, gt=0.0, le=1800.0)
    TEST_BROAD_TIMEOUT_SECONDS: float = Field(default=300.0, gt=0.0, le=1800.0)
    TEST_BROAD_MAX_TESTS: int = Field(default=500, ge=1, le=10000)

    ENVIRONMENT: Annotated[Environment, BeforeValidator(_normalize_lower)] = "development"
    LOG_LEVEL: Annotated[LogLevel, BeforeValidator(_normalize_upper)] = "INFO"

    # Reliability, Heartbeats, Watchdog & Dead Letters
    RUN_HEARTBEAT_INTERVAL_SECONDS: float = Field(default=30.0, gt=0.0, le=300.0)
    TASK_MAX_DURATION_SECONDS: float = Field(default=1800.0, gt=0.0, le=86400.0)
    CELERY_TASK_MAX_RETRIES: int = Field(default=3, ge=0, le=20)
    STUCK_SWEEP_INTERVAL_SECONDS: float = Field(default=60.0, gt=0.0, le=3600.0)
    STUCK_THRESHOLD_QUEUED_SECONDS: int = Field(default=300, ge=30, le=86400)
    STUCK_THRESHOLD_ANALYZING_SECONDS: int = Field(default=600, ge=30, le=86400)
    STUCK_THRESHOLD_CODING_SECONDS: int = Field(default=600, ge=30, le=86400)
    STUCK_THRESHOLD_TESTING_SECONDS: int = Field(default=900, ge=30, le=86400)
    STUCK_THRESHOLD_REVIEWING_SECONDS: int = Field(default=600, ge=30, le=86400)
    STUCK_THRESHOLD_CREATING_PR_SECONDS: int = Field(default=300, ge=30, le=86400)
    WORKER_METRICS_HOST: str = "127.0.0.1"
    WORKER_METRICS_PORT: int = Field(default=9101, ge=0, le=65535)
    METRICS_TOKEN: Annotated[SecretStr | None, BeforeValidator(_empty_to_none)] = None

    def stuck_thresholds_by_status(self) -> dict[str, int]:
        """Return per-stage inactivity thresholds in seconds for running statuses."""
        return {
            "QUEUED": self.STUCK_THRESHOLD_QUEUED_SECONDS,
            "ANALYZING": self.STUCK_THRESHOLD_ANALYZING_SECONDS,
            "CODING": self.STUCK_THRESHOLD_CODING_SECONDS,
            "TESTING": self.STUCK_THRESHOLD_TESTING_SECONDS,
            "REVIEWING": self.STUCK_THRESHOLD_REVIEWING_SECONDS,
            "CREATING_PR": self.STUCK_THRESHOLD_CREATING_PR_SECONDS,
        }

    def resolved_broker_url(self) -> str:
        """Return the Celery broker URL (CELERY_BROKER_URL or fallback to REDIS_URL)."""
        broker = self.CELERY_BROKER_URL or self.REDIS_URL
        if broker is None:
            raise ConfigurationError("CELERY_BROKER_URL or REDIS_URL must be configured")
        return str(broker)

    def require_database_url(self) -> str:
        """Return validated asyncpg DATABASE_URL or fail fast if unconfigured."""
        if self.DATABASE_URL is None:
            raise ConfigurationError("DATABASE_URL must be configured for worker execution")
        return str(self.DATABASE_URL)

    def postgres_psycopg_dsn(self) -> str:
        """Return a psycopg-compatible PostgreSQL DSN derived from DATABASE_URL."""
        raw = self.require_database_url()
        if raw.startswith("postgresql+asyncpg://"):
            return "postgresql://" + raw.removeprefix("postgresql+asyncpg://")
        return raw

    def node_token_budgets(self) -> dict[str, int]:
        """Return configured combined input+output token ceilings keyed by workflow node."""
        return {
            "understand_issue": self.NODE_TOKEN_BUDGET_UNDERSTAND_ISSUE,
            "investigate": self.NODE_TOKEN_BUDGET_INVESTIGATE,
            "refine": self.NODE_TOKEN_BUDGET_REFINE,
            "create_plan": self.NODE_TOKEN_BUDGET_CREATE_PLAN,
            "repair_plan": self.NODE_TOKEN_BUDGET_REPAIR_PLAN,
            "generate_edits": self.NODE_TOKEN_BUDGET_GENERATE_EDITS,
            "repair": self.NODE_TOKEN_BUDGET_REPAIR,
            "review": self.NODE_TOKEN_BUDGET_REVIEW,
        }

    def require_sandbox_client_config(self) -> tuple[str, str]:
        """Return validated (SANDBOX_MANAGER_URL, SANDBOX_API_TOKEN) for coding stages."""
        if self.SANDBOX_MANAGER_URL is None:
            raise ConfigurationError("SANDBOX_MANAGER_URL must be configured for sandbox calls")
        if self.SANDBOX_API_TOKEN is None or not self.SANDBOX_API_TOKEN.get_secret_value().strip():
            raise ConfigurationError("SANDBOX_API_TOKEN must be configured for sandbox calls")
        return (
            str(self.SANDBOX_MANAGER_URL).rstrip("/"),
            self.SANDBOX_API_TOKEN.get_secret_value().strip(),
        )

    @model_validator(mode="after")
    def _validate_provider_keys(self) -> WorkerSettings:
        if not self.GROQ_API_KEY.get_secret_value().strip():
            raise ValueError("GROQ_API_KEY must not be empty")
        if self.LLM_PRIMARY_MAX_COMPLETION_TOKENS > self.LLM_PRIMARY_TPM // 2:
            raise ValueError(
                "LLM_PRIMARY_MAX_COMPLETION_TOKENS must be at most half of LLM_PRIMARY_TPM",
            )
        if self.LLM_PRIMARY_MAX_COMPLETION_TOKENS >= self.LLM_MAX_REQUEST_TOKENS:
            raise ValueError(
                "LLM_PRIMARY_MAX_COMPLETION_TOKENS must be less than LLM_MAX_REQUEST_TOKENS",
            )
        if self.LLM_FALLBACK_MAX_COMPLETION_TOKENS > self.LLM_FALLBACK_TPM // 2:
            raise ValueError(
                "LLM_FALLBACK_MAX_COMPLETION_TOKENS must be at most half of LLM_FALLBACK_TPM",
            )
        return self


def format_settings_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors without exposing secret input values."""
    details: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "settings"
        details.append(f"- {loc}: {err['msg']}")
    return "Invalid or missing agent-worker configuration:\n" + "\n".join(details)


def load_worker_settings() -> WorkerSettings:
    """Load and validate worker settings, failing fast with a clear error."""
    try:
        return WorkerSettings()
    except ValidationError as exc:
        raise ConfigurationError(format_settings_error(exc)) from exc
