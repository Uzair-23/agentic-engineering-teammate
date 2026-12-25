"""Deterministic diff review pre-checks, citation verification, and final outcome policy."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from shared_schemas import ImplementationPlan
from shared_schemas.review import (
    DeterministicPreChecks,
    ReviewReport,
    ReviewRisk,
    VerificationOutcome,
)
from shared_schemas.testing import TestRunResult

from policies.diff_guard import scan_added_lines_for_secrets
from policies.edit_validation import approved_scope_paths
from tools.sandbox_client import GitDiffResult

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_LINE_RANGE_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")
_CI_DOCKER_MANIFEST_NAMES = frozenset(
    {"pyproject.toml", "dockerfile", "docker-compose.yml", "docker-compose.yaml", "makefile"}
)


def _is_test_file(path: str) -> bool:
    p = PurePosixPath(path.strip().lstrip("./"))
    name = p.name.lower()
    if p.parts and p.parts[0].lower() in {"tests", "test"}:
        return True
    return name.startswith("test_") or name.endswith("_test.py")


def _is_ci_docker_manifest(path: str) -> bool:
    norm = path.strip().lstrip("./").lower()
    name = PurePosixPath(norm).name
    if norm.startswith(".github/workflows/"):
        return True
    if name in _CI_DOCKER_MANIFEST_NAMES or "dockerfile" in name:
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def _is_dependency_manifest(path: str) -> bool:
    norm = path.strip().lstrip("./").lower()
    name = PurePosixPath(norm).name
    return name in {"pyproject.toml", "uv.lock", "poetry.lock", "pipfile", "pipfile.lock"} or (
        name.startswith("requirements") and name.endswith(".txt")
    )


def compute_deterministic_prechecks(
    diff: GitDiffResult,
    *,
    approved_plan: ImplementationPlan,
) -> DeterministicPreChecks:
    """Compute objective diff facts before invoking the review LLM."""
    allowed = set(approved_scope_paths(approved_plan))
    changed_paths = [f.path.strip().lstrip("./") for f in diff.files]

    outside_scope = [p for p in changed_paths if p not in allowed]
    ci_docker_manifest = [p for p in changed_paths if _is_ci_docker_manifest(p)]

    source_changed = any(p.endswith(".py") and not _is_test_file(p) for p in changed_paths)
    test_changed = any(_is_test_file(p) for p in changed_paths)
    source_without_tests = source_changed and not test_changed

    new_deps: list[str] = []
    total_changed_lines = 0
    whitespace_lines = 0
    current_file = ""

    for line in diff.diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip().lstrip("./")
            continue
        if line.startswith(("+++ ", "--- ", "diff --git ", "index ", "@@ ")):
            continue
        if line.startswith("+") or line.startswith("-"):
            total_changed_lines += 1
            body = line[1:]
            if not body.strip():
                whitespace_lines += 1
            if line.startswith("+") and _is_dependency_manifest(current_file) and body.strip():
                new_deps.append(f"{current_file}: {body.strip()[:120]}")

    churn_ratio = round(whitespace_lines / total_changed_lines, 4) if total_changed_lines else 0.0
    secret_hits = scan_added_lines_for_secrets(diff.diff_text)

    return DeterministicPreChecks(
        files_outside_plan_scope=outside_scope,
        new_dependencies_added=new_deps[:20],
        ci_docker_manifest_changes=ci_docker_manifest,
        source_without_test_changes=source_without_tests,
        whitespace_only_churn_ratio=churn_ratio,
        secret_hits=secret_hits,
        files_changed=diff.files_changed,
        insertions=diff.insertions,
        deletions=diff.deletions,
    )


def trim_diff_for_budget(diff_text: str, *, max_chars: int) -> tuple[str, bool]:
    """Trim diff text deterministically at line boundary if it exceeds `max_chars`."""
    if len(diff_text) <= max_chars:
        return diff_text, False
    marker = "\n... [diff truncated for token budget; review_incomplete=true]\n"
    keep = max(0, max_chars - len(marker))
    sliced = diff_text[:keep]
    last_nl = sliced.rfind("\n")
    if last_nl > 0:
        sliced = sliced[:last_nl]
    return sliced + marker, True


def _extract_diff_hunk_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    hunks: dict[str, list[tuple[int, int]]] = {}
    current_file: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip().lstrip("./")
            hunks.setdefault(current_file, [])
            continue
        if line.startswith("+++ "):
            current_file = None
            continue
        if current_file is not None:
            m = _HUNK_HEADER_RE.match(line)
            if m:
                start = int(m.group(1))
                length = int(m.group(2)) if m.group(2) is not None else 1
                end = max(start, start + max(1, length) - 1)
                hunks[current_file].append((start, end))
    return hunks


def _citation_exists_in_diff(
    file_path: str | None,
    line_range: str | None,
    *,
    hunks: dict[str, list[tuple[int, int]]],
    diff_files_set: set[str],
) -> bool:
    if not file_path:
        return True
    norm_file = file_path.strip().lstrip("./")
    if norm_file not in diff_files_set and norm_file not in hunks:
        return False
    if not line_range:
        return True
    m = _LINE_RANGE_RE.fullmatch(line_range.strip())
    if not m:
        return False
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) is not None else start
    if end < start:
        return False
    file_hunks = hunks.get(norm_file, [])
    if not file_hunks:
        return True
    return any(not (end < hs or start > he) for hs, he in file_hunks)


def verify_review_report(
    report: ReviewReport,
    *,
    diff_text: str,
    diff_files: list[str],
    known_test_ids: set[str],
    review_incomplete: bool = False,
) -> ReviewReport:
    """Deterministically verify cited diff locations and test coverage claims."""
    hunks = _extract_diff_hunk_ranges(diff_text)
    diff_files_set = {p.strip().lstrip("./") for p in diff_files}

    def _verify_risks(risks: list[ReviewRisk]) -> list[ReviewRisk]:
        verified: list[ReviewRisk] = []
        for risk in risks:
            ok = _citation_exists_in_diff(
                risk.file,
                risk.line_range,
                hunks=hunks,
                diff_files_set=diff_files_set,
            )
            verified.append(risk.model_copy(update={"verified": ok}))
        return verified

    coverage = report.test_coverage
    cited = [c.strip() for c in coverage.cited_tests if c.strip()]
    has_valid_test_cite = any(
        c in known_test_ids
        or c.split("::", 1)[0].lstrip("./") in diff_files_set
        or any(tid.startswith(c) for tid in known_test_ids)
        for c in cited
    )
    if coverage.covers_reported_behavior in {"yes", "no"} and not has_valid_test_cite:
        coverage = coverage.model_copy(update={"covers_reported_behavior": "unclear"})

    return report.model_copy(
        update={
            "correctness_risks": _verify_risks(report.correctness_risks),
            "security_risks": _verify_risks(report.security_risks),
            "test_coverage": coverage,
            "review_incomplete": bool(report.review_incomplete or review_incomplete),
        }
    )


def compute_final_outcome(
    *,
    relevant_result: TestRunResult,
    broad_result: TestRunResult | None,
    review_report: ReviewReport | None,
    pre_checks: DeterministicPreChecks,
    repair_stop_reason: str | None = None,
) -> tuple[VerificationOutcome, list[str]]:
    """Pure deterministic function deciding ready_for_review vs needs_human_review."""
    reasons: list[str] = []

    if repair_stop_reason:
        reasons.append(repair_stop_reason)

    if relevant_result.classification != "passed":
        if relevant_result.classification == "environment_failure":
            reasons.append(
                str(relevant_result.environment_failure_kind or "ENVIRONMENT_FAILURE").upper()
            )
        else:
            reasons.append(f"RELEVANT_TESTS_{relevant_result.classification.upper()}")

    if broad_result is not None and broad_result.classification not in {"passed", "no_tests"}:
        reasons.append(f"BROAD_TESTS_{broad_result.classification.upper()}")

    if pre_checks.files_outside_plan_scope:
        reasons.append("OUT_OF_SCOPE_CHANGES")
    if pre_checks.secret_hits:
        reasons.append("SECRET_DETECTED")

    if review_report is None:
        reasons.append("REVIEW_MISSING")
    else:
        if review_report.review_incomplete:
            reasons.append("REVIEW_INCOMPLETE")
        if not review_report.matches_plan:
            reasons.append("PLAN_MISMATCH")
        high_risks = [
            r
            for r in (*review_report.correctness_risks, *review_report.security_risks)
            if r.verified and r.severity == "high"
        ]
        if high_risks:
            reasons.append("HIGH_SEVERITY_FINDING")

    deduped: list[str] = []
    for r in reasons:
        if r not in deduped:
            deduped.append(r)

    if not deduped:
        return "ready_for_review", []
    return "needs_human_review", deduped
