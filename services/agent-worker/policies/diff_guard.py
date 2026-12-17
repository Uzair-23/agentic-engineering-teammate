"""Deterministic diff inspection and added-line secret scanning for Phase 5."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from shared_schemas import ImplementationPlan

from policies.edit_validation import approved_scope_paths
from tools.sandbox_client import GitDiffResult

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_BINARY_MARKER_RE = re.compile(r"^(?:GIT binary patch|Binary files .+ differ)$", re.MULTILINE)

_PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
_KNOWN_TOKEN_RE = re.compile(
    r"(?:"
    r"gh[pousr]_[A-Za-z0-9_]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|gsk_[A-Za-z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}"
    r")"
)
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\b(?:api_key|secret_key|private_key|access_token|auth_token|password|passwd)\b"""
    r"""\s*[:=]\s*['"][A-Za-z0-9_/+=-]{12,}['"]"""
)


@dataclass(frozen=True)
class DiffInspectionResult:
    """Result of deterministic diff scope, cap, format, and secret checks."""

    valid: bool
    failure_reason: str | None = None
    blocking_errors: list[str] = field(default_factory=list)
    changed_files: tuple[str, ...] = ()
    changed_python_files: tuple[str, ...] = ()
    secret_hits: tuple[str, ...] = ()


def _normalize_diff_path(raw: str) -> str:
    parts = [p for p in raw.strip().split("/") if p not in {"", "."}]
    return PurePosixPath(*parts).as_posix() if parts else raw.strip()


def scan_added_lines_for_secrets(diff_text: str) -> list[str]:
    """Scan only added diff lines for private keys and credential/token patterns.

    Returns anonymized rule descriptions (never includes raw secret values).
    """
    hits: list[str] = []
    current_file = "<unknown>"
    for line_no, raw_line in enumerate(diff_text.splitlines(), start=1):
        if raw_line.startswith("+++ b/"):
            current_file = raw_line[6:].strip()
            continue
        if raw_line.startswith("+++ "):
            continue
        if not raw_line.startswith("+"):
            continue
        added = raw_line[1:]
        if _PRIVATE_KEY_RE.search(added):
            hits.append(f"private_key_header in {current_file} (diff line {line_no})")
        elif _KNOWN_TOKEN_RE.search(added):
            hits.append(f"token_pattern in {current_file} (diff line {line_no})")
        elif _SECRET_ASSIGN_RE.search(added):
            hits.append(f"secret_assignment in {current_file} (diff line {line_no})")
    return hits


def inspect_and_validate_diff(
    diff: GitDiffResult,
    *,
    approved_plan: ImplementationPlan,
    max_diff_lines: int = 500,
    max_diff_bytes: int = 65_536,
) -> DiffInspectionResult:
    """Deterministically verify diff scope, size, binary/mode constraints, and secret absence."""
    allowed_set = set(approved_scope_paths(approved_plan))
    changed_files: list[str] = []
    seen_files: set[str] = set()

    for f in diff.files:
        norm = _normalize_diff_path(f.path)
        if norm not in seen_files:
            seen_files.add(norm)
            changed_files.append(norm)

    for raw_line in diff.diff_text.splitlines():
        m = _DIFF_HEADER_RE.match(raw_line)
        if m:
            for side in (m.group(1), m.group(2)):
                norm = _normalize_diff_path(side)
                if norm not in seen_files:
                    seen_files.add(norm)
                    changed_files.append(norm)

    out_of_scope = [p for p in changed_files if p not in allowed_set]
    if out_of_scope:
        return DiffInspectionResult(
            valid=False,
            failure_reason="SCOPE_VIOLATION",
            blocking_errors=[
                f"Diff includes files outside approved plan scope: {', '.join(out_of_scope)}"
            ],
            changed_files=tuple(changed_files),
        )

    if _BINARY_MARKER_RE.search(diff.diff_text):
        return DiffInspectionResult(
            valid=False,
            failure_reason="EDIT_APPLY_FAILED",
            blocking_errors=["Binary patch content is forbidden in diff"],
            changed_files=tuple(changed_files),
        )

    for raw_line in diff.diff_text.splitlines():
        if raw_line.startswith(("old mode ", "new mode ")):
            return DiffInspectionResult(
                valid=False,
                failure_reason="EDIT_APPLY_FAILED",
                blocking_errors=[f"File mode change is forbidden in diff: {raw_line}"],
                changed_files=tuple(changed_files),
            )

    secret_hits = scan_added_lines_for_secrets(diff.diff_text)
    if secret_hits:
        return DiffInspectionResult(
            valid=False,
            failure_reason="SECRET_DETECTED",
            blocking_errors=[f"Potential secret detected in diff: {'; '.join(secret_hits)}"],
            changed_files=tuple(changed_files),
            secret_hits=tuple(secret_hits),
        )

    diff_lines = len(diff.diff_text.splitlines())
    diff_bytes = len(diff.diff_text.encode("utf-8"))
    if diff.truncated or diff_lines > max_diff_lines or diff_bytes > max_diff_bytes:
        return DiffInspectionResult(
            valid=False,
            failure_reason="EDIT_APPLY_FAILED",
            blocking_errors=[
                f"Diff exceeds configured caps (lines={diff_lines}/{max_diff_lines}, "
                f"bytes={diff_bytes}/{max_diff_bytes}, truncated={diff.truncated})"
            ],
            changed_files=tuple(changed_files),
        )

    changed_py = tuple(p for p in changed_files if p.endswith(".py"))
    return DiffInspectionResult(
        valid=True,
        failure_reason=None,
        blocking_errors=[],
        changed_files=tuple(changed_files),
        changed_python_files=changed_py,
    )
