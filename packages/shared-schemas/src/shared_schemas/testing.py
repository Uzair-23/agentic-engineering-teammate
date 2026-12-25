"""Structured test execution & deterministic classification schemas (Phase 6)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TestPhase = Literal["baseline", "relevant", "broad", "rerun"]

TestClassification = Literal[
    "passed",
    "code_failure",
    "environment_failure",
    "collection_error",
    "timeout",
    "oom",
    "no_tests",
    "internal_error",
    "usage_error",
]

EnvironmentFailureKind = Literal[
    "dependencies_not_installed",
    "missing_third_party_dependency",
    "network_blocked",
    "sandbox_oom",
    "sandbox_timeout",
    "unknown",
]

FailureOrigin = Literal["pre_existing", "regression", "new_test_failure"]


class _StrictTestingModel(BaseModel):
    """Base model forbidding extra fields for strict test result schemas."""

    model_config = ConfigDict(extra="forbid")


class TestCounts(_StrictTestingModel):
    """Aggregate test outcome counts for a single test run."""

    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)


class TestFailure(_StrictTestingModel):
    """Structured record for a single failing or erroring test case."""

    test_id: str = Field(min_length=1)
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    message: str = ""
    excerpt: str = ""
    repo_frames: list[str] = Field(default_factory=list)
    origin: FailureOrigin | None = None
    flaky: bool = False


class TestRunResult(_StrictTestingModel):
    """Structured, deterministic summary of a sandboxed pytest run."""

    phase: TestPhase
    command: str = Field(min_length=1)
    exit_code: int
    duration_s: float = Field(ge=0.0)
    counts: TestCounts = Field(default_factory=TestCounts)
    failures: list[TestFailure] = Field(default_factory=list)
    classification: TestClassification
    environment_failure_kind: EnvironmentFailureKind | None = None
    flaky: bool = False
    output_truncated: bool = False
    truncated_failures_count: int = Field(default=0, ge=0)
    reason: str | None = None
    baseline_cached: bool = False
