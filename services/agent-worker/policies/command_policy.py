"""Pure, dependency-free command allowlist policy for test commands.

This module uses only the Python standard library and never executes any command.
Phase 5 sandbox execution can import or move this module directly.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath

_SHELL_METACHAR_RE = re.compile(r"[;&|><`$(){}*?!\\\n\r\t\x00]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NODEID_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\[\]-]*$")
_K_EXPR_RE = re.compile(r"^[A-Za-z0-9_.\[\] \-]+$")
_M_EXPR_RE = re.compile(r"^[A-Za-z0-9_ \-]+$")

_ALLOWED_EXECUTABLES = frozenset({"pytest"})

ALLOWED_PYTEST_BOOLEAN_FLAGS: frozenset[str] = frozenset(
    {
        "-v",
        "--verbose",
        "-vv",
        "-vvv",
        "-q",
        "--quiet",
        "-x",
        "--exitfirst",
        "-s",
        "--no-header",
        "--no-summary",
        "-ra",
        "-rs",
        "-rA",
        "-rf",
        "-rP",
        "--strict-markers",
        "--strict-config",
        "--ff",
        "--failed-first",
        "--lf",
        "--last-failed",
        "--nf",
        "--new-first",
    }
)

_ALLOWED_TB_MODES = frozenset({"short", "long", "line", "no", "native", "auto"})
_ALLOWED_CAPTURE_MODES = frozenset({"no", "sys", "fd", "tee-sys"})

_SENSITIVE_EXACT_NAMES = frozenset({".netrc", ".npmrc", ".pypirc", "credentials"})
_SENSITIVE_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
_SENSITIVE_PREFIXES = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
    "credentials.",
    "service-account",
)


class CommandPolicyError(ValueError):
    """Raised when a command violates the command allowlist policy."""


@dataclass(frozen=True)
class CommandValidationResult:
    """Result of validating a single command string against the allowlist."""

    allowed: bool
    executable: str | None = None
    argv: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    reason: str | None = None


def _fail(reason: str) -> CommandValidationResult:
    return CommandValidationResult(allowed=False, reason=reason)


def _is_unsafe_repo_path(raw_path: str) -> str | None:
    if not raw_path or raw_path.strip() != raw_path:
        return "Target path must be non-empty without surrounding whitespace"
    if raw_path.startswith(("/", "\\")) or (len(raw_path) >= 2 and raw_path[1] == ":"):
        return f"Absolute paths are forbidden in test commands: {raw_path!r}"
    if "\\" in raw_path:
        return f"Backslashes are forbidden in test commands: {raw_path!r}"

    segments = [part for part in raw_path.split("/") if part not in {"", "."}]
    if not segments:
        return f"Invalid empty target path: {raw_path!r}"
    if any(part == ".." for part in segments):
        return f"Path traversal ('..') is forbidden in test commands: {raw_path!r}"
    if segments[0] == ".git" or ".git" in segments:
        return f".git paths are forbidden in test commands: {raw_path!r}"

    for part in segments[:-1]:
        lowered = part.lower()
        if lowered in {".secrets", "secrets"} or lowered.startswith(".env"):
            return f"Sensitive directory is forbidden in test commands: {raw_path!r}"

    filename = segments[-1].lower()
    if (
        filename in _SENSITIVE_EXACT_NAMES
        or any(filename.endswith(ext) for ext in _SENSITIVE_EXTENSIONS)
        or any(filename.startswith(prefix) for prefix in _SENSITIVE_PREFIXES)
        or "credentials" in filename
    ):
        return f"Sensitive file is forbidden in test commands: {raw_path!r}"

    return None


def _validate_pytest_target(token: str) -> tuple[str | None, str | None]:
    parts = token.split("::")
    path_part = parts[0]
    err = _is_unsafe_repo_path(path_part)
    if err is not None:
        return None, err

    for nodeid_part in parts[1:]:
        if not nodeid_part or not _NODEID_SEGMENT_RE.fullmatch(nodeid_part):
            return None, f"Invalid pytest nodeid segment in {token!r}"

    normalized = PurePosixPath(*[p for p in path_part.split("/") if p not in {"", "."}]).as_posix()
    return normalized, None


def _validate_flag_value(flag: str, value: str) -> str | None:
    if flag == "--maxfail":
        if not value.isdigit() or int(value) < 1:
            return f"--maxfail requires a positive integer, got {value!r}"
        return None
    if flag == "--durations":
        if not value.isdigit():
            return f"--durations requires a non-negative integer, got {value!r}"
        return None
    if flag == "--tb":
        if value not in _ALLOWED_TB_MODES:
            return f"--tb mode {value!r} is not allowlisted"
        return None
    if flag == "--capture":
        if value not in _ALLOWED_CAPTURE_MODES:
            return f"--capture mode {value!r} is not allowlisted"
        return None
    if flag == "-k":
        if not value or value.startswith("-") or not _K_EXPR_RE.fullmatch(value):
            return f"Unsafe -k filter expression: {value!r}"
        return None
    if flag == "-m":
        if not value or value.startswith("-") or not _M_EXPR_RE.fullmatch(value):
            return f"Unsafe -m marker expression: {value!r}"
        return None
    return f"Flag {flag!r} is not allowlisted"


def validate_allowed_command(command: str) -> CommandValidationResult:
    """Validate a test command string against the strict allowlist policy."""
    if not isinstance(command, str) or not command.strip():
        return _fail("Command must be a non-empty string")

    stripped = command.strip()
    if _CONTROL_CHAR_RE.search(stripped):
        return _fail("Command contains forbidden control characters or newlines")
    if _SHELL_METACHAR_RE.search(stripped):
        return _fail("Command contains forbidden shell metacharacters")

    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError as exc:
        return _fail(f"Malformed command quoting: {exc}")

    if not tokens:
        return _fail("Command must not be empty")

    first = tokens[0]
    if _ENV_ASSIGNMENT_RE.match(first):
        return _fail("Environment variable assignments are forbidden")
    if first not in _ALLOWED_EXECUTABLES:
        return _fail(f"Executable {first!r} is outside the command allowlist")

    target_paths: list[str] = []
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGNMENT_RE.match(tok):
            return _fail(f"Environment assignments are forbidden: {tok!r}")

        if tok in ALLOWED_PYTEST_BOOLEAN_FLAGS:
            idx += 1
            continue

        if tok.startswith("--") and "=" in tok:
            flag, value = tok.split("=", 1)
            if flag not in {"--maxfail", "--durations", "--tb", "--capture"}:
                return _fail(f"Flag {flag!r} is not allowlisted")
            err = _validate_flag_value(flag, value)
            if err is not None:
                return _fail(err)
            idx += 1
            continue

        if tok in {"--maxfail", "--durations", "--tb", "--capture", "-k", "-m"}:
            if idx + 1 >= len(tokens):
                return _fail(f"Flag {tok!r} requires a value")
            value = tokens[idx + 1]
            err = _validate_flag_value(tok, value)
            if err is not None:
                return _fail(err)
            idx += 2
            continue

        if tok.startswith("-"):
            return _fail(f"Flag {tok!r} is not allowlisted")

        normalized_path, path_err = _validate_pytest_target(tok)
        if path_err is not None or normalized_path is None:
            return _fail(path_err or f"Invalid target {tok!r}")
        target_paths.append(normalized_path)
        idx += 1

    return CommandValidationResult(
        allowed=True,
        executable="pytest",
        argv=tuple(tokens),
        target_paths=tuple(target_paths),
        reason=None,
    )


def is_allowed_command(command: str) -> bool:
    """Return True if `command` passes `validate_allowed_command`."""
    return validate_allowed_command(command).allowed


def ensure_allowed_command(command: str) -> CommandValidationResult:
    """Validate `command` and raise `CommandPolicyError` if disallowed."""
    result = validate_allowed_command(command)
    if not result.allowed:
        raise CommandPolicyError(result.reason or "Command violates allowlist policy")
    return result
