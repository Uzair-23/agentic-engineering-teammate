from __future__ import annotations

import fnmatch
import os
import stat
from pathlib import Path, PurePosixPath

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        ".env",
        ".tox",
        ".nox",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".next",
        ".nuxt",
        ".turbo",
        "target",
        ".eggs",
        "htmlcov",
    }
)

_BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pyc",
        ".pyo",
        ".pyd",
        ".so",
        ".dll",
        ".dylib",
        ".exe",
        ".bin",
        ".o",
        ".a",
        ".lib",
        ".class",
        ".jar",
        ".war",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".whl",
    }
)

_SENSITIVE_EXACT_NAMES: frozenset[str] = frozenset(
    {
        ".netrc",
        ".npmrc",
        ".pypirc",
        "credentials",
    }
)

_SENSITIVE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
    }
)

_SENSITIVE_PREFIXES: tuple[str, ...] = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
    "credentials.",
    "service-account",
)

RIPGREP_EXCLUDE_GLOBS: tuple[str, ...] = (
    "!.git/**",
    "!.venv/**",
    "!venv/**",
    "!env/**",
    "!.tox/**",
    "!.nox/**",
    "!node_modules/**",
    "!dist/**",
    "!build/**",
    "!__pycache__/**",
    "!.mypy_cache/**",
    "!.pytest_cache/**",
    "!.ruff_cache/**",
    "!.next/**",
    "!target/**",
    "!*.egg-info/**",
    "!**/.env*",
    "!*.pem",
    "!*.key",
    "!*.p12",
    "!*.pfx",
    "!id_rsa*",
    "!id_ed25519*",
    "!id_dsa*",
    "!id_ecdsa*",
    "!*credentials*",
    "!service-account*",
    "!**/.netrc",
    "!**/.npmrc",
    "!**/.pypirc",
)


class ToolSecurityError(ValueError):
    """Base error raised when a repository tool detects an unsafe path or access."""


class PathTraversalError(ToolSecurityError):
    """Raised when a path escapes the repository workspace root."""


class SensitiveFileAccessError(ToolSecurityError):
    """Raised when a path matches the sensitive credentials/key denylist."""


class ToolTimeoutError(TimeoutError):
    """Raised when a bounded repository tool exceeds its execution timeout."""


def is_ignored_dir(name: str) -> bool:
    """Return True if a directory should be excluded from repository indexing."""
    lowered = name.lower()
    return lowered in IGNORED_DIRS or fnmatch.fnmatch(lowered, "*.egg-info")


def is_sensitive_path(relative_path: str) -> bool:
    """Return True if a path matches the sensitive file denylist."""
    posix = relative_path.replace("\\", "/")
    parts = [part for part in posix.split("/") if part and part != "."]
    if not parts:
        return False

    for part in parts[:-1]:
        lowered_dir = part.lower()
        if lowered_dir in {".secrets", "secrets"} or lowered_dir.startswith(".env"):
            return True

    filename = parts[-1].lower()
    if filename in _SENSITIVE_EXACT_NAMES:
        return True
    if any(filename.endswith(ext) for ext in _SENSITIVE_EXTENSIONS):
        return True
    if any(filename.startswith(prefix) for prefix in _SENSITIVE_PREFIXES):
        return True
    return "credentials" in filename


def is_binary_file(file_path: Path, *, sample_bytes: int = 4096) -> bool:
    """Heuristically detect binary files by extension or null bytes without executing them."""
    if file_path.suffix.lower() in _BINARY_EXTENSIONS:
        return True
    try:
        with file_path.open("rb") as handle:
            chunk = handle.read(sample_bytes)
    except OSError:
        return True
    return b"\x00" in chunk


def validate_repo_path(repo_root: Path, relative_path: str) -> tuple[Path, str]:
    """Validate that `relative_path` stays inside `repo_root` and is not sensitive.

    Returns `(resolved_absolute_path, normalized_posix_relative_path)`.
    """
    if not relative_path or "\x00" in relative_path:
        raise PathTraversalError("Path must be non-empty and must not contain null bytes")

    raw_stripped = relative_path.strip()
    if not raw_stripped:
        raise PathTraversalError("Path must not be empty")

    # Reject POSIX absolute paths, UNC paths, Windows drive-qualified paths, and backslashes
    # attempting root/drive escapes before normalizing to relative POSIX segments.
    if raw_stripped.startswith(("/", "\\")) or (len(raw_stripped) >= 2 and raw_stripped[1] == ":"):
        raise PathTraversalError(f"Absolute paths are forbidden: {relative_path!r}")

    candidate_input = Path(raw_stripped)
    if candidate_input.is_absolute():
        raise PathTraversalError(f"Absolute paths are forbidden: {relative_path!r}")

    posix_parts = [p for p in raw_stripped.replace("\\", "/").split("/") if p not in {"", "."}]
    if not posix_parts:
        raise PathTraversalError("Path must resolve to a file or subdirectory inside workspace")
    if any(part == ".." for part in posix_parts):
        raise PathTraversalError(f"Path traversal ('..') is forbidden: {relative_path!r}")

    resolved_root = repo_root.resolve()
    current = resolved_root
    for segment in posix_parts:
        current = current / segment
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            resolved_link = current.resolve()
            if not resolved_link.is_relative_to(resolved_root):
                raise PathTraversalError(f"Symlink escapes repository workspace: {relative_path!r}")

    resolved_target = (resolved_root / Path(*posix_parts)).resolve()
    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        raise PathTraversalError(f"Path escapes repository workspace: {relative_path!r}")

    normalized_rel = PurePosixPath(*posix_parts).as_posix()
    if is_sensitive_path(normalized_rel):
        raise SensitiveFileAccessError(
            f"Access to sensitive file is blocked by policy: {normalized_rel!r}"
        )

    return resolved_target, normalized_rel
