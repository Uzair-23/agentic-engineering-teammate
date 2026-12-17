"""Thin re-export of `shared_schemas.command_policy` (zero duplicated logic)."""

from shared_schemas.command_policy import (
    ALLOWED_PYTEST_BOOLEAN_FLAGS,
    CommandPolicyError,
    CommandValidationResult,
    ensure_allowed_command,
    is_allowed_command,
    validate_allowed_command,
)

__all__ = [
    "ALLOWED_PYTEST_BOOLEAN_FLAGS",
    "CommandPolicyError",
    "CommandValidationResult",
    "ensure_allowed_command",
    "is_allowed_command",
    "validate_allowed_command",
]
