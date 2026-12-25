from __future__ import annotations


class SandboxError(Exception):
    """Base exception for sandbox-manager operations."""

    error_code: str = "SANDBOX_ERROR"
    http_status: int = 500


class SandboxConfigurationError(SandboxError):
    """Raised when sandbox-manager settings are missing or invalid."""

    error_code = "SANDBOX_CONFIGURATION_ERROR"
    http_status = 500


class SandboxValidationError(SandboxError):
    """Raised when caller inputs fail validation."""

    error_code = "SANDBOX_VALIDATION_ERROR"
    http_status = 422


class SandboxNotFoundError(SandboxError):
    """Raised when a sandbox container for run_id does not exist."""

    error_code = "SANDBOX_NOT_FOUND"
    http_status = 404


class SandboxConflictError(SandboxError):
    """Raised when a sandbox for run_id already exists."""

    error_code = "SANDBOX_CONFLICT"
    http_status = 409


class SandboxConcurrencyLimitError(SandboxError):
    """Raised when SANDBOX_MAX_CONCURRENT active sandboxes are already running."""

    error_code = "SANDBOX_CONCURRENCY_LIMIT"
    http_status = 429


class SandboxPolicyViolationError(SandboxError):
    """Raised when a created container fails pre-exec security policy audit."""

    error_code = "SANDBOX_POLICY_VIOLATION"
    http_status = 500


class SandboxCheckoutError(SandboxError):
    """Raised when the one-shot checkout container or GitHub preflight fails."""

    error_code = "SANDBOX_CHECKOUT_ERROR"
    http_status = 502


class SandboxTimeoutError(SandboxError):
    """Raised when a sandbox command exceeds its configured timeout."""

    error_code = "SANDBOX_TIMEOUT"
    http_status = 408


class SandboxWorkspaceLimitError(SandboxError):
    """Raised when a sandbox workspace exceeds SANDBOX_MAX_WORKSPACE_MB."""

    error_code = "SANDBOX_WORKSPACE_LIMIT_EXCEEDED"
    http_status = 413


class SandboxOOMError(SandboxError):
    """Raised when a sandbox process is killed by the cgroup OOM killer."""

    error_code = "SANDBOX_OOM_KILLED"
    http_status = 500


class SandboxStateMismatchError(SandboxError):
    """Raised when sandbox workspace diff hash does not match expected state."""

    error_code = "SANDBOX_STATE_MISMATCH"
    http_status = 409


class SandboxCommandPolicyError(SandboxError):
    """Raised when an exec command violates the strict command allowlist."""

    error_code = "COMMAND_NOT_ALLOWED"
    http_status = 422


class SandboxEditError(SandboxError):
    """Raised when an all-or-nothing edit batch fails validation or application."""

    error_code = "EDIT_FAILED"
    http_status = 422

    def __init__(self, message: str, *, failures: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.failures = failures or []


class SandboxToolError(SandboxError):
    """Raised when an in-container repository tool returns an error."""

    error_code = "SANDBOX_TOOL_ERROR"
    http_status = 422

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "SANDBOX_TOOL_ERROR",
        http_status: int = 422,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.http_status = http_status
