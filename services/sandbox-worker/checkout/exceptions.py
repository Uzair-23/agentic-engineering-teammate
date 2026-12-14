from __future__ import annotations


class CheckoutError(Exception):
    """Base exception for isolated sandbox repository checkout errors."""


class CheckoutConfigurationError(CheckoutError):
    """Raised when sandbox checkout settings are missing or invalid."""


class WorkspacePathError(CheckoutError):
    """Raised when a workspace path escapes or violates the configured root."""


class RepositorySizeLimitError(CheckoutError):
    """Raised when an API-reported repository exceeds REPO_MAX_SIZE_MB."""


class RepositoryFileCountLimitError(CheckoutError):
    """Raised when a checked-out repository exceeds REPO_MAX_FILE_COUNT."""


class GitAuthenticationLeakError(CheckoutError):
    """Raised when a credential or token is detected in .git/config."""


class GitCheckoutTimeoutError(CheckoutError):
    """Raised when a git subprocess exceeds the configured checkout timeout."""


class GitCheckoutFailedError(CheckoutError):
    """Raised when git clone or rev-parse exits with a non-zero status."""
